import { useEffect, useState } from "react";
import { api } from "../api/client";
import type { DataSource, DataSources as Sources } from "../api/types";
import { Drawer, Seg } from "./ui";

// The Data sources panel: what feeds the lab, what each source unlocks, how to connect it, and the Schwab sign-in.
// Opened from the top bar badge, or from anywhere with window.dispatchEvent(new Event(OPEN_SOURCES_EVENT)).
export const OPEN_SOURCES_EVENT = "gexlab:open-sources";
export const openSources = () => window.dispatchEvent(new Event(OPEN_SOURCES_EVENT));
// Fired after the user picks a source, with the ticker in detail, so an open map refreshes at once.
export const SOURCE_CHANGED_EVENT = "gexlab:source-changed";

const CHOICE_LABEL: Record<string, string> = { auto: "Auto", schwab: "Schwab", alpaca: "Alpaca", cboe: "Cboe" };
const CHOICE_TITLE: Record<string, string> = {
  auto: "Schwab while it is connected, otherwise Alpaca",
  schwab: "Always Schwab; falls back to Alpaca, with a note on the map, if Schwab cannot serve",
  alpaca: "Always Alpaca, even with Schwab connected",
};

function SourcePicker({ ticker, data, onChange }: { ticker: string; data: Sources; onChange: (d: Sources) => void }) {
  const c = data.choices?.[ticker];
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  if (!c) return null;
  const pick = async (v: string) => {
    if (v === c.value || busy) return;
    setBusy(true);
    setErr(null);
    try {
      onChange(await api.setSourcePref(ticker, v));
      window.dispatchEvent(new CustomEvent(SOURCE_CHANGED_EVENT, { detail: ticker }));
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <Seg
        label={`${ticker} source`}
        value={c.value}
        options={c.options.map((o) => ({ value: o, label: CHOICE_LABEL[o] ?? o, title: CHOICE_TITLE[o], disabled: busy }))}
        onChange={pick}
      />
      {err && <span className="source-err">{err}</span>}
    </>
  );
}

const STATE_TEXT: Record<string, string> = {
  connected: "Connected",
  expiring: "Sign-in ending",
  signed_out: "Signed out",
  no_keys: "Not set up",
  not_installed: "Not installed",
  off: "Off",
  error: "Failing",
  standby: "Standby",
  configured: "Configured",
  cooling: "Blocked",
  unused: "Not used",
  demo: "Demo",
};
const TONE: Record<string, "ok" | "warn" | "off"> = {
  connected: "ok",
  demo: "ok",
  expiring: "warn",
  signed_out: "warn",
  error: "warn",
  cooling: "warn",
};

const SOURCE_NAME: Record<string, string> = { ibkr: "IBKR", alpaca: "Alpaca", schwab: "Schwab", cboe: "Cboe", occ: "OCC", demo: "Demo" };

function hoursText(h: number | null | undefined): string | null {
  if (h == null) return null;
  return h >= 48 ? `${Math.floor(h / 24)} days left` : `${Math.max(0, Math.floor(h))} hours left`;
}

/** Badge state: amber when a source the user set up needs attention (Schwab sign-in ending or ended, a failure). */
function needsAttention(d: Sources | null): DataSource | null {
  if (!d) return null;
  const s = d.sources.find((x) => x.id === "schwab");
  if (s && ["expiring", "signed_out", "error"].includes(s.state)) return s;
  const ib = d.sources.find((x) => x.id === "ibkr");
  if (ib && ib.required && ib.state === "error") return ib;
  const a = d.sources.find((x) => x.id === "alpaca");
  if (a && a.required && a.state === "no_keys") return a;
  return null;
}

export function SourcesBadge({ data, onOpen }: { data: Sources | null; onOpen: () => void }) {
  const warn = needsAttention(data);
  const schwab = data?.sources.find((s) => s.id === "schwab");
  const title = warn
    ? `${warn.name}: ${STATE_TEXT[warn.state] ?? warn.state}. Click for details.`
    : "Where the data comes from, and how to connect more sources";
  return (
    <button type="button" className={`chip sources-btn ${warn ? "warn" : ""}`} onClick={onOpen} title={title}>
      <span className={`dot ${warn ? "stale" : ""}`} aria-hidden />
      Data sources
      {schwab?.state === "expiring" && <span className="sources-left">{hoursText(schwab.hours_left)}</span>}
    </button>
  );
}

/** One line under the top bar while the Schwab sign-in is ending or has ended (hidden in Present mode). */
export function SourcesBanner({ data, hidden, onOpen }: { data: Sources | null; hidden: boolean; onOpen: () => void }) {
  const s = data?.sources.find((x) => x.id === "schwab");
  if (hidden || !s || !["expiring", "signed_out"].includes(s.state)) return null;
  if (s.state === "signed_out" && s.hours_left == null) return null; // never signed in: no nagging, the panel says it
  return (
    <div className="update-banner warn" role="status">
      <span>
        <b>{s.state === "expiring" ? `Schwab sign-in ends in ${hoursText(s.hours_left)?.replace(" left", "")}.` : "Schwab sign-in ended."}</b>{" "}
        Schwab asks for a browser sign-in every 7 days. Until then SPX and NDX use the fallback sources.
      </span>
      <button type="button" className="btn ghost" onClick={onOpen}>
        Sign in to Schwab
      </button>
    </div>
  );
}

function SourceRow({ s }: { s: DataSource }) {
  const [open, setOpen] = useState(s.state === "no_keys" && s.required);
  const tone = TONE[s.state] ?? "off";
  const left = s.id === "schwab" ? hoursText(s.hours_left) : null;
  return (
    <li className="source-row">
      <div className="source-head">
        <span className={`source-state ${tone}`}>
          <span className="dot" aria-hidden />
          {STATE_TEXT[s.state] ?? s.state}
        </span>
        <b>{s.name}</b>
        <span className="source-tag">{s.required ? "required" : "optional"}</span>
        {left && <span className="source-tag">{left}</span>}
      </div>
      <dl className="source-facts">
        <dt>Powers</dt>
        <dd>{s.tickers.join(", ") || "nothing right now"}</dd>
        <dt>Delay</dt>
        <dd>{s.delay}</dd>
      </dl>
      <p>{s.detail}</p>
      {s.last_error && s.state !== "error" && <p className="source-err">Last error: {s.last_error}</p>}
      <button type="button" className="linkish" aria-expanded={open} onClick={() => setOpen((o) => !o)}>
        {open ? "Hide setup" : "How to connect"}
      </button>
      {open && <p className="source-setup">{s.setup}</p>}
    </li>
  );
}

function SchwabSignIn({ data, onDone }: { data: Sources; onDone: (d: Sources) => void }) {
  const [step, setStep] = useState<"idle" | "opened" | "busy">("idle");
  const [pasted, setPasted] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const [ok, setOk] = useState(false);
  const s = data.sources.find((x) => x.id === "schwab");

  const start = async () => {
    setErr(null);
    setOk(false);
    // Open the tab inside the click (browsers block a window opened after an await), then point it at Schwab.
    const tab = window.open("about:blank", "_blank");
    if (!tab) {
      setErr("The browser blocked the new tab. Allow pop-ups for this page and click again.");
      return;
    }
    tab.opener = null;
    try {
      const { url } = await api.schwabLoginUrl();
      tab.location.href = url;
      setStep("opened");
    } catch (e) {
      tab.close();
      setErr(e instanceof Error ? e.message : String(e));
    }
  };
  const finish = async () => {
    setStep("busy");
    setErr(null);
    try {
      const d = await api.schwabLogin(pasted.trim());
      setPasted("");
      setStep("idle");
      setOk(true);
      onDone(d);
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
      setStep("opened");
    }
  };
  if (!s || !data.schwab_signin.available) return null;

  return (
    <section className="schwab-signin">
      <h3>{s.state === "connected" || s.state === "expiring" ? "Renew the Schwab sign-in" : "Sign in to Schwab"}</h3>
      <ol>
        <li>
          <button type="button" className="btn primary" onClick={start} disabled={step === "busy"}>
            Open Schwab sign-in
          </button>{" "}
          A Schwab page opens in a new tab. Sign in and approve the app.
        </li>
        <li>
          Schwab then sends the tab to an address that does not load (<code>https://127.0.0.1/?code=...</code>). That is
          expected. Copy the whole address from that tab right away: the code expires in about 30 seconds.
        </li>
        <li className="signin-paste">
          <input
            type="url"
            placeholder="Paste the address here"
            value={pasted}
            onChange={(e) => setPasted(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && pasted.trim() && step !== "busy" && finish()}
            aria-label="Address Schwab sent you to"
            spellCheck={false}
            autoComplete="off"
          />
          <button type="button" className="btn primary" onClick={finish} disabled={!pasted.trim() || step === "busy"}>
            {step === "busy" ? "Signing in" : "Finish sign-in"}
          </button>
        </li>
      </ol>
      {ok && <p className="source-ok">Signed in. SPX and NDX switch to Schwab on the next refresh.</p>}
      {err && <p className="source-err">{err}</p>}
      {data.schwab_signin.local_only && (
        <p className="source-note">
          For safety the sign-in works only from the computer that runs the lab. On a headless server, open the lab
          through an SSH tunnel.
        </p>
      )}
    </section>
  );
}

export function SourcesDrawer({
  open,
  onClose,
  data,
  error,
  onChange,
}: {
  open: boolean;
  onClose: () => void;
  data: Sources | null;
  error: Error | null;
  onChange: (d: Sources) => void;
}) {
  return (
    <Drawer open={open} onClose={onClose} title="Data sources">
      {!data ? (
        <p>{error ? `Could not read the sources: ${error.message}` : "Loading."}</p>
      ) : (
        <>
          <section>
            <h3>Right now</h3>
            <table className="routes-table">
              <tbody>
                {Object.entries(data.routes).map(([t, src]) => (
                  <tr key={t}>
                    <th scope="row">{t}</th>
                    <td>{src ? SOURCE_NAME[src] ?? src : "No source: set one up below"}</td>
                    <td className="routes-pick">
                      <SourcePicker ticker={t} data={data} onChange={onChange} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {data.choices && Object.keys(data.choices).length > 0 && (
              <p className="source-note">
                Pick a source where a ticker has two. Auto uses Schwab while it is connected. The choice is saved by the
                lab, so every browser sees the same map.
              </p>
            )}
            <p>
              Alpaca is the only source you need. Schwab is optional and adds real-time SPX and NDX for anyone with a
              Schwab account. The recorder and the studies always use the same sources, whatever is connected here.
            </p>
          </section>
          <section>
            <h3>Sources</h3>
            <ul className="source-list">
              {data.sources.map((s) => (
                <SourceRow key={s.id} s={s} />
              ))}
            </ul>
          </section>
          <SchwabSignIn data={data} onDone={onChange} />
        </>
      )}
    </Drawer>
  );
}

/** Listen for openSources() from anywhere (a map error, the banner). */
export function useOpenSourcesEvent(open: () => void) {
  useEffect(() => {
    window.addEventListener(OPEN_SOURCES_EVENT, open);
    return () => window.removeEventListener(OPEN_SOURCES_EVENT, open);
  }, [open]);
}
