import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import api, { formatApiErrorDetail } from "@/lib/api";
import { InsufficientCreditsModal } from "@/components/InsufficientCreditsModal";
import { ShieldCheck, Zap } from "lucide-react";

const FACTCHECK_COST = 4000;
const button = "px-3 py-2 border border-border font-mono text-xs uppercase hover:border-primary/60 disabled:opacity-50";

export default function FactCheck({ bookId, report, onChange }) {
  const queryClient = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [short, setShort] = useState(false);
  const [rewriting, setRewriting] = useState(null);
  const [text, setText] = useState("");

  const send = async (path, body) => {
    setBusy(true);
    setError("");
    try {
      await api.post(`/books/${bookId}/factcheck${path}`, body);
      setRewriting(null);
      await onChange();
      queryClient.invalidateQueries({ queryKey: ["credits-balance"] });
    } catch (e) {
      if (e.response?.status === 402) setShort(true);
      else setError(formatApiErrorDetail(e.response?.data?.detail));
    }
    setBusy(false);
  };

  const flags = report?.flags || [];
  const open = flags.filter((f) => !f.resolution);

  return (
    <section className="mt-12 border-t border-border pt-6" data-testid="factcheck">
      <p className="font-mono text-accent text-xs tracking-widest mb-3">// FACT CHECK</p>

      {(!report || report.status === "failed") && (
        <>
          {report && <p className="font-mono text-xs text-destructive mb-3">The last check failed. You were refunded.</p>}
          <button className={`${button} flex items-center gap-2`} disabled={busy} onClick={() => send("")} data-testid="factcheck-start">
            <ShieldCheck className="w-4 h-4" /> fact check this book — <Zap className="w-3 h-3" />{FACTCHECK_COST.toLocaleString()} NC
          </button>
          <p className="font-mono text-xs text-muted-foreground mt-3">An AI compares the book with its sources. It can miss things. Nothing changes unless you say so.</p>
        </>
      )}

      {report?.status === "running" && (
        <>
          <p className="font-mono text-xs text-primary">checking... this takes a few minutes. <span className="blink-cursor">█</span></p>
          <button className={`${button} mt-3`} disabled={busy} onClick={() => send("")}>still stuck after 30 minutes? retry free</button>
        </>
      )}

      {report?.status === "done" && (
        <>
          <p className="font-mono text-xs text-muted-foreground mb-4" data-testid="factcheck-summary">
            {flags.length === 0 ? "Nothing flagged. That is not a guarantee." : `${flags.length} flagged, ${open.length} waiting for you.`}
          </p>
          {flags.map((f) => (
            <div key={f.id} className="border border-border p-4 mb-3" data-testid={`factcheck-flag-${f.id}`}>
              <p className={`font-mono text-xs uppercase mb-2 ${f.verdict === "wrong" ? "text-destructive" : "text-accent"}`}>
                {f.verdict === "wrong" ? "wrong" : "couldn't verify"} · {f.chapter}
              </p>
              <p className="font-serif text-lg mb-2">{f.sentence}</p>
              <p className="font-mono text-xs text-muted-foreground mb-3">{f.reason}{f.source ? ` [${f.source}]` : ""}</p>
              {f.resolution ? (
                <p className="font-mono text-xs text-primary">{f.resolution}</p>
              ) : rewriting === f.id ? (
                <>
                  <textarea value={text} onChange={(e) => setText(e.target.value)} rows={3}
                    className="w-full bg-transparent border border-primary/60 outline-none px-3 py-2 font-serif mb-2" />
                  <div className="flex gap-2">
                    <button className={button} disabled={busy || !text.trim()} onClick={() => send(`/${f.id}`, { action: "rewrite", text })}>save</button>
                    <button className={button} onClick={() => setRewriting(null)}>cancel</button>
                  </div>
                </>
              ) : (
                <div className="flex flex-wrap gap-2">
                  <button className={button} disabled={busy} onClick={() => send(`/${f.id}`, { action: "keep" })}>keep</button>
                  <button className={button} disabled={busy} onClick={() => send(`/${f.id}`, { action: "remove" })}>remove</button>
                  <button className={button} disabled={busy} onClick={() => { setRewriting(f.id); setText(f.sentence); }}>rewrite it myself</button>
                </div>
              )}
            </div>
          ))}
        </>
      )}

      {error && <p className="font-mono text-xs text-destructive mt-3">{error}</p>}
      {short && (
        <InsufficientCreditsModal onClose={() => setShort(false)} requiredNC={FACTCHECK_COST}
          availableNC={queryClient.getQueryData(["credits-balance"])?.balance ?? 0} actionLabel="A fact check" />
      )}
    </section>
  );
}
