import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Sparkles } from "lucide-react";
import {
  createContext,
  type KeyboardEvent,
  type ReactNode,
  use,
  useEffect,
  useRef,
  useState,
} from "react";
import { Link, useLocation } from "react-router";

import {
  api,
  type CopilotChat,
  type CopilotDraft,
  type CopilotOrderDraft,
  type CopilotQuestion,
  type CopilotScanDraft,
} from "../api";
import { formatCount, formatMoney, formatPrice, formatTime } from "../format";
import { Loading } from "../ui";

interface Shared {
  isOpen: boolean;
  setOpen: (open: boolean) => void;
  chat: number | null;
  setChat: (id: number | null) => void;
  /** Open the panel and ask this in a new conversation. */
  ask: (text: string) => void;
  /** A question that waits until the co-pilot is ready. */
  wanted: string | null;
  setWanted: (text: string | null) => void;
}

const CopilotContext = createContext<Shared | null>(null);

function useShared(): Shared {
  const shared = use(CopilotContext);
  if (!shared) throw new Error("The co-pilot is missing around this page");
  return shared;
}

export const useCopilot = () =>
  useQuery({ queryKey: ["copilot"], queryFn: api.copilot, staleTime: 30_000 });

const isBusy = (question: CopilotQuestion | undefined) =>
  question?.state === "waiting" || question?.state === "working";

export function CopilotProvider({ children }: { children: ReactNode }) {
  const [isOpen, setOpen] = useState(false);
  const [chat, setChat] = useState<number | null>(null);
  const [wanted, setWanted] = useState<string | null>(null);
  const ask = (text: string) => {
    setChat(null);
    setWanted(text);
    setOpen(true);
  };
  return (
    <CopilotContext value={{ isOpen, setOpen, chat, setChat, ask, wanted, setWanted }}>
      <div className={isOpen ? "with-copilot" : undefined}>
        {children}
        {isOpen && <Panel />}
      </div>
    </CopilotContext>
  );
}

/** Opens and closes the panel. */
export function CopilotToggle() {
  const { isOpen, setOpen } = useShared();
  return (
    <button
      className="quiet copilot-toggle"
      aria-label="Co-pilot"
      aria-expanded={isOpen}
      onClick={() => setOpen(!isOpen)}
    >
      <Sparkles aria-hidden="true" />
      <span className="word">Co-pilot</span>
    </button>
  );
}

/** Asks one question about what is next to it. */
export function Ask({ text, children }: { text: string; children: ReactNode }) {
  const { ask } = useShared();
  return (
    <button className="quiet" title={`Ask the co-pilot: ${text}`} onClick={() => ask(text)}>
      {children}
    </button>
  );
}

const IDEAS: [RegExp, string[]][] = [
  [
    /^\/open-interest/,
    [
      "What does open interest say about Nifty, and what speaks against a trade now?",
      "How did my open interest strategies do in tests?",
    ],
  ],
  [
    /^\/risk/,
    ["What is my largest risk, and how would a hedge look?", "What happens if Nifty falls 5%?"],
  ],
  [
    /^\/trading/,
    ["How are my open trades doing?", "Draft a Nifty iron condor for the next expiry on paper"],
  ],
  [/^\/(backtests|lab)/, ["Which of my tests can I trust?", "What should I test next?"]],
  [
    /^\/scanner/,
    [
      "Which shares match my scans, and how do they look?",
      "Draft a scan for shares near their one-year high with rising volume",
    ],
  ],
  [/^\/signals/, ["Are my TradingView signals working?"]],
  [/^\/market-data/, ["Is everything ready for trading today?"]],
];
const ALWAYS = ["Why am I up or down today?", "Is there anything I should look at now?"];

function Panel() {
  const shared = useShared();
  const { chat, setChat, setOpen, wanted, setWanted } = shared;
  const { pathname } = useLocation();
  const queryClient = useQueryClient();
  const settings = useCopilot();
  const [text, setText] = useState("");
  const [showEarlier, setShowEarlier] = useState(false);
  const input = useRef<HTMLTextAreaElement>(null);
  const isOn = settings.data?.is_on && settings.data.has_key;

  const talk = useQuery({
    queryKey: ["chat", chat],
    queryFn: () => api.chat(chat ?? 0),
    enabled: chat !== null,
    refetchInterval: (query) => (isBusy(query.state.data?.questions.at(-1)) ? 1_000 : false),
  });
  const show = (found: CopilotChat) => {
    queryClient.setQueryData(["chat", found.id], found);
    setChat(found.id);
    void queryClient.invalidateQueries({ queryKey: ["chats"] });
  };
  const ask = useMutation({
    mutationFn: ({ to, words }: { to: number | null; words: string }) =>
      api.askCopilot(to, { text: words, path: pathname }),
    onSuccess: (found) => {
      show(found);
      setText("");
    },
    // Nothing that was asked gets lost.
    onError: (_, { words }) => setText(words),
  });
  const { mutate } = ask;
  useEffect(() => {
    if (wanted === null || !settings.data) return;
    setWanted(null);
    setShowEarlier(false);
    if (isOn) mutate({ to: null, words: wanted });
    else setText(wanted);
  }, [wanted, settings.data, isOn, mutate, setWanted]);
  useEffect(() => {
    input.current?.focus();
  }, [chat, isOn]);

  const questions = chat === null ? [] : (talk.data?.questions ?? []);
  const last = questions.at(-1);
  const busy = isBusy(last) || ask.isPending;
  const stop = useMutation({
    mutationFn: api.stopQuestion,
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["chat", chat] }),
  });
  const send = () => {
    if (text.trim() && !busy) ask.mutate({ to: chat, words: text });
  };
  const onKey = (event: KeyboardEvent) => {
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      send();
    }
  };
  const end = useRef<HTMLDivElement>(null);
  useEffect(() => {
    // Newer browsers return a promise here, which React would take for a clean-up function.
    void end.current?.scrollIntoView({ block: "nearest" });
  }, [last?.id, last?.state]);
  const ideas = [...(IDEAS.find(([path]) => path.test(pathname))?.[1] ?? []), ...ALWAYS];

  return (
    <aside
      className="copilot"
      aria-label="Co-pilot"
      onKeyDown={(event) => event.key === "Escape" && setOpen(false)}
    >
      <div className="copilot-head">
        <h2>Co-pilot</h2>
        {isOn && (
          <>
            <button
              className="quiet"
              onClick={() => {
                setChat(null);
                setShowEarlier(false);
              }}
            >
              New
            </button>
            <button
              className="quiet"
              aria-expanded={showEarlier}
              onClick={() => setShowEarlier(!showEarlier)}
            >
              Earlier
            </button>
          </>
        )}
        <Link to="/copilot" className="small">
          Settings
        </Link>
        <button className="quiet" aria-label="Close the co-pilot" onClick={() => setOpen(false)}>
          ✕
        </button>
      </div>
      <div className="copilot-body">
        {settings.isError && <p className="bad-text">Not available. {settings.error.message}</p>}
        {settings.data && !isOn && <NotReady hasKey={settings.data.has_key} />}
        {showEarlier && (
          <Earlier
            current={chat}
            onChoose={(id) => {
              setChat(id);
              setShowEarlier(false);
            }}
            onDeleted={(id) => id === chat && setChat(null)}
          />
        )}
        {!showEarlier && isOn && chat === null && !ask.isPending && (
          <>
            <p className="muted">
              Ask about your accounts, risk, orders, tests or a share. It can look things up and
              prepare drafts. It cannot place an order.
            </p>
            <div className="ideas">
              {ideas.map((idea) => (
                <button
                  key={idea}
                  className="quiet"
                  onClick={() => ask.mutate({ to: null, words: idea })}
                >
                  {idea}
                </button>
              ))}
            </div>
          </>
        )}
        {!showEarlier && (
          <>
            {talk.isError && (
              <p className="bad-text">This conversation is unavailable. {talk.error.message}</p>
            )}
            {questions.map((question) => (
              <Exchange key={question.id} question={question} />
            ))}
            {last && isBusy(last) && (
              <div className="row" style={{ alignItems: "center" }}>
                <button
                  className="quiet"
                  disabled={stop.isPending}
                  onClick={() => stop.mutate(last.id)}
                >
                  Stop
                </button>
              </div>
            )}
            <div ref={end} />
          </>
        )}
      </div>
      {isOn && !showEarlier && (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            send();
          }}
        >
          {(ask.error ?? stop.error) && (
            <p className="bad-text">{(ask.error ?? stop.error)?.message}</p>
          )}
          <textarea
            ref={input}
            aria-label="Your question"
            rows={2}
            maxLength={4000}
            value={text}
            placeholder={chat === null ? "Ask a question" : "Ask a follow-up"}
            onChange={(event) => setText(event.target.value)}
            onKeyDown={onKey}
          />
          <button disabled={busy || !text.trim()}>Ask</button>
        </form>
      )}
    </aside>
  );
}

function NotReady({ hasKey }: { hasKey: boolean }) {
  return (
    <p className="notice">
      {hasKey ? (
        <>
          The co-pilot is off. <Link to="/copilot">See what it does and switch it on</Link>
        </>
      ) : (
        <>
          The co-pilot needs an AI key. <Link to="/lab/ai">Add one</Link>, and then{" "}
          <Link to="/copilot">switch it on</Link>.
        </>
      )}
    </p>
  );
}

function Earlier({
  current,
  onChoose,
  onDeleted,
}: {
  current: number | null;
  onChoose: (id: number) => void;
  onDeleted: (id: number) => void;
}) {
  const queryClient = useQueryClient();
  const chats = useQuery({ queryKey: ["chats"], queryFn: api.chats });
  const remove = useMutation({
    mutationFn: api.deleteChat,
    onSuccess: async (_, id) => {
      onDeleted(id);
      await queryClient.invalidateQueries({ queryKey: ["chats"] });
      await queryClient.invalidateQueries({ queryKey: ["brief"] });
    },
  });
  if (chats.isError) return <p className="bad-text">Not available. {chats.error.message}</p>;
  if (!chats.data) return <Loading />;
  if (chats.data.length === 0) return <p className="muted">There are no conversations yet.</p>;
  return (
    <>
      {remove.isError && <p className="bad-text">Not deleted. {remove.error.message}</p>}
      <ul className="earlier">
        {chats.data.map((chat) => (
          <li key={chat.id} aria-current={chat.id === current || undefined}>
            <div>
              <button className="link" onClick={() => onChoose(chat.id)}>
                {chat.title}
              </button>
              <div className="muted small">{formatTime(chat.created_at)}</div>
            </div>
            <button
              className="quiet"
              aria-label={`Delete ${chat.title}`}
              disabled={remove.isPending}
              onClick={() =>
                window.confirm("Delete this conversation?") && remove.mutate(chat.id)
              }
            >
              Delete
            </button>
          </li>
        ))}
      </ul>
    </>
  );
}

function Exchange({ question }: { question: CopilotQuestion }) {
  return (
    <>
      <div className="asked">{question.text}</div>
      <Answer question={question} />
    </>
  );
}

export function Answer({ question }: { question: CopilotQuestion }) {
  const { state, answer, error, unchecked, looked_at, drafts, tokens } = question;
  if (isBusy(question)) {
    return (
      <p className="muted" aria-live="polite">
        {question.is_stuck
          ? "Nothing has picked this up yet. Check that the co-pilot service is running."
          : `${question.doing ?? "Waiting for the co-pilot"}…`}
      </p>
    );
  }
  if (state === "failed") return <p className="bad-text">{error}</p>;
  if (state === "cancelled") return <p className="muted">Stopped</p>;
  const labels = [...new Set(looked_at.filter((item) => item.ok).map((item) => item.label))];
  return (
    <div className="answer">
      <Prose text={answer ?? ""} />
      {unchecked.length > 0 && (
        <p className="notice warn small">
          Not found in your data, so check before you rely on it: {unchecked.join(", ")}
        </p>
      )}
      {drafts.map((draft) => (
        <Draft key={draft.id} draft={draft} />
      ))}
      <details className="muted small">
        <summary>
          {labels.length > 0 ? `Based on ${labels.length} ${labels.length === 1 ? "look-up" : "look-ups"}` : "Nothing was looked up"}
        </summary>
        <ul>
          {labels.map((label) => (
            <li key={label}>{label}</li>
          ))}
          <li>
            {formatTime(question.created_at)}, {formatCount(tokens)} tokens
          </li>
        </ul>
      </details>
    </div>
  );
}

/** Paragraphs, "- " lists and **bold**. Anything else stays plain text, links included. */
function Prose({ text }: { text: string }) {
  const blocks: { isList: boolean; lines: string[] }[] = [];
  let isNew = true;
  for (const line of text.split("\n")) {
    if (!line.trim()) {
      isNew = true;
      continue;
    }
    const item = /^\s*[-•*]\s+(.*)/.exec(line);
    const last = blocks.at(-1);
    if (last && last.isList === (item !== null) && (!isNew || last.isList)) {
      last.lines.push(item?.[1] ?? line);
    } else blocks.push({ isList: item !== null, lines: [item?.[1] ?? line] });
    isNew = false;
  }
  return blocks.map((block, index) =>
    block.isList ? (
      <ul key={index}>
        {block.lines.map((line, n) => (
          <li key={n}>{bold(line)}</li>
        ))}
      </ul>
    ) : (
      <p key={index}>{bold(block.lines.join(" "))}</p>
    ),
  );
}

const bold = (line: string) =>
  line.split(/\*\*(.+?)\*\*/).map((part, n) => (n % 2 ? <strong key={n}>{part}</strong> : part));

function Draft({ draft }: { draft: CopilotDraft }) {
  return (
    <section className="card draft" aria-label={`Draft: ${draft.body.name}`}>
      <h3>
        <span className="tag">Draft</span> {draft.body.name}
      </h3>
      {draft.kind === "order" ? <OrderPart draft={draft} /> : <ScanPart draft={draft} />}
    </section>
  );
}

function OrderPart({ draft }: { draft: CopilotOrderDraft }) {
  const { preview, body, group_id } = draft;
  return (
    <>
      <p className="muted small">
        {preview.account}
        {preview.is_live && " (real money)"}, prices from {formatTime(draft.created_at)}
      </p>
      <ul className="plain">
        {preview.legs.map((leg) => (
          <li key={leg.contract}>
            {leg.side === "buy" ? "Buy" : "Sell"} {leg.lots} ×{" "}
            <span className="code">{leg.contract}</span>
            {leg.price && ` at about ${formatPrice(leg.price)}`}
          </li>
        ))}
      </ul>
      <p className="small">
        {preview.worst && `Most it can lose at expiry: ${formatMoney(preview.worst, preview.currency)}. `}
        {preview.margin && `Margin: about ${formatMoney(preview.margin, preview.currency)}. `}
        {body.stop_loss
          ? `Stop loss: ${formatMoney(body.stop_loss, preview.currency)}.`
          : "No stop loss."}
      </p>
      {preview.failed.length > 0 && (
        <p className="bad-text small">It would be refused now. {preview.failed.join(". ")}</p>
      )}
      {group_id === null ? (
        <Link to={`/trading/new?draft=${draft.id}`}>Open in the order form</Link>
      ) : (
        <p className="small">
          You placed this. <Link to="/trading/orders">See the order</Link>
        </p>
      )}
    </>
  );
}

function ScanPart({ draft }: { draft: CopilotScanDraft }) {
  return (
    <>
      <p className="muted small">
        {draft.preview.match === "all" ? "All of these" : "Any of these"}
      </p>
      <ul>
        {draft.preview.rules.map((rule) => (
          <li key={rule}>{rule}</li>
        ))}
      </ul>
      <Link to={`/scanner/new?draft=${draft.id}`}>Open in the scanner</Link>
    </>
  );
}

/** Today's morning brief, on the overview. */
export function Brief() {
  const { setChat, setOpen } = useShared();
  const queryClient = useQueryClient();
  const settings = useCopilot();
  const isOn = settings.data?.is_on ?? false;
  const brief = useQuery({
    queryKey: ["brief"],
    queryFn: api.brief,
    enabled: isOn,
    refetchInterval: (query) =>
      isBusy(query.state.data?.questions[0]) ? 1_500 : settings.data?.brief_on ? 60_000 : false,
  });
  const write = useMutation({
    mutationFn: api.writeBrief,
    onSuccess: (found) => queryClient.setQueryData(["brief"], found),
  });
  if (!isOn) {
    return settings.data ? (
      <section>
        <h2>Morning brief</h2>
        <p className="muted">
          The AI co-pilot can write one before trading starts.{" "}
          <Link to="/copilot">See what it does</Link>
        </p>
      </section>
    ) : null;
  }
  const question = brief.data?.questions[0];
  return (
    <section className="card">
      <div className="heading">
        <h2>Morning brief</h2>
        <div className="row">
          {question && !isBusy(question) && (
            <button
              className="quiet"
              onClick={() => {
                setChat(brief.data?.id ?? null);
                setOpen(true);
              }}
            >
              Ask about it
            </button>
          )}
          <button
            className="quiet"
            disabled={write.isPending || isBusy(question)}
            onClick={() => write.mutate()}
          >
            {question ? "Write it again" : "Write it now"}
          </button>
        </div>
      </div>
      {question ? (
        <Answer question={question} />
      ) : (
        <p className="muted">
          {settings.data?.brief_on
            ? "It is written at 08:40 on trading days."
            : "Not written today."}
        </p>
      )}
      {(brief.error ?? write.error) && (
        <p className="bad-text">Not available. {(brief.error ?? write.error)?.message}</p>
      )}
    </section>
  );
}
