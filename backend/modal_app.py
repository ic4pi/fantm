"""fantm API on Modal.

Each book is written by its own `write_book` job, so it doesn't depend on the
web server staying up. A job that dies is restarted when the book is next opened.

    modal secret create fantm-env \
      DATABASE_URL='postgresql://...' \
      JWT_SECRET='(32+ random chars)' \
      GROQ_API_KEY='gsk_...' \
      CORS_ORIGINS='https://fantm.ink,https://YOUR-FANTM.vercel.app'

    modal deploy backend/modal_app.py

URL will be https://jeremy-f-wall--fantm-web.us-east.modal.run
Set that as REACT_APP_BACKEND_URL on the Vercel frontend, then redeploy.
Stripe keys are optional — without them, books still generate; Store checkout
stays off.
"""

import modal

app = modal.App("fantm")

image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("libpq5")
    .pip_install_from_requirements("backend/requirements.prod.txt")
    .add_local_dir("backend", "/root/backend")
)


@app.function(
    image=image,
    secrets=[modal.Secret.from_name("fantm-env")],
    timeout=7200,
)
async def write_book(book_id: str):
    import sys

    sys.path.insert(0, "/root/backend")
    from generation import run_generation

    await run_generation(book_id)


@app.function(
    image=image,
    secrets=[modal.Secret.from_name("fantm-env")],
    timeout=3600,
)
async def check_book(book_id: str):
    import sys

    sys.path.insert(0, "/root/backend")
    from factcheck import run_factcheck

    await run_factcheck(book_id)


@app.function(
    image=image,
    secrets=[modal.Secret.from_name("fantm-env")],
    timeout=600,
)
async def preview(book_id: str, chapter: int) -> str:
    import sys

    sys.path.insert(0, "/root/backend")
    from generation import preview_chapter

    return await preview_chapter(book_id, chapter)


@app.local_entrypoint()
def test_chapter(book_id: str, chapter: int = 1):
    """modal run backend/modal_app.py::test_chapter --book-id <id>
    Prints one rewritten chapter. Saves and charges nothing. Chapter 0 is the first section."""
    print(preview.remote(book_id, chapter))


@app.function(
    image=image,
    secrets=[modal.Secret.from_name("fantm-env")],
    timeout=3600,
    scaledown_window=600,
)
@modal.asgi_app()
def web():
    import sys

    sys.path.insert(0, "/root/backend")
    import books
    from server import app as fastapi_app

    books.spawn_generation = write_book.spawn.aio
    books.spawn_factcheck = check_book.spawn.aio

    return fastapi_app
