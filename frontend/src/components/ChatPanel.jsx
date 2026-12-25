import { useEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import { describeToolCall, streamChat } from "../api.js";

const QUICK_PROMPTS = [
  "Kuch spicy veg lao under 300",
  "Show me top rated dishes",
  "View my cart",
  "Order kar do",
];

function UsualCard({ usual, onOrderUsual, disabled }) {
  if (!usual?.found || !usual.restaurant) return null;
  const items = usual.items || [];

  return (
    <div className={`usual-card ${!usual.orderable ? "blocked" : ""}`}>
      <div className="usual-header">
        <div>
          <strong>Your usual from {usual.restaurant.name}?</strong>
          <div className="muted tiny">
            Ordered {usual.count} {usual.count === 1 ? "time" : "times"} ·{" "}
            {usual.restaurant.city}
          </div>
        </div>
        <span className="pill subtle">₹{usual.current_total}</span>
      </div>

      <ul className="confirm-items">
        {items.map((item) => (
          <li key={item.dish_id}>
            <span>
              {item.quantity} × {item.name}
              {item.price_changed && (
                <span className="muted tiny"> (was ₹{item.previous_unit_price})</span>
              )}
            </span>
            <strong>₹{item.current_line_total}</strong>
          </li>
        ))}
      </ul>

      {usual.price_changed && (
        <div className="alert warning small">
          Price changed since last time (was ₹{usual.previous_total}, now ₹
          {usual.current_total}).
        </div>
      )}

      {!usual.orderable && usual.blocked_reasons?.length > 0 && (
        <div className="alert error small">
          Cannot reorder right now: {usual.blocked_reasons.join(" · ")}
        </div>
      )}

      {usual.orderable && (
        <button
          type="button"
          className="btn primary small"
          disabled={disabled}
          onClick={() =>
            onOrderUsual(`Order my usual from ${usual.restaurant.name}`)
          }
        >
          Order my usual
        </button>
      )}
    </div>
  );
}

function PreviewCard({ interrupt, onConfirm, disabled }) {
  const preview = interrupt.preview || {};
  const restaurant = preview.restaurant || {};
  const items = preview.items || [];
  const isHighValue = interrupt.type === "confirm_high_value";

  return (
    <div className={`confirm-card ${isHighValue ? "high-value" : ""}`}>
      <div className="confirm-header">
        <strong>
          {isHighValue ? "High-Value Confirmation" : "Confirm Your Order"}
        </strong>
        <span className="pill subtle">COD</span>
      </div>

      {isHighValue ? (
        <p className="confirm-warning">
          This order is <strong>₹{preview.total}</strong>, which is above ₹2000.
          Confirm again to place it.
        </p>
      ) : (
        <>
          <div className="confirm-restaurant">
            {restaurant.name || restaurant.id || "Restaurant"}
            {restaurant.city ? ` · ${restaurant.city}` : ""}
          </div>
          <ul className="confirm-items">
            {items.map((item) => (
              <li key={item.dish_id}>
                <span>
                  {item.quantity} × {item.name}
                </span>
                <strong>₹{item.line_total}</strong>
              </li>
            ))}
          </ul>
          <div className="confirm-total">
            <span>Total</span>
            <strong>₹{preview.total ?? 0}</strong>
          </div>
        </>
      )}

      <div className="confirm-actions">
        <button
          type="button"
          className="btn primary"
          disabled={disabled}
          onClick={() => onConfirm("yes")}
        >
          {isHighValue ? "Yes, place order" : "Yes"}
        </button>
        <button
          type="button"
          className="btn secondary"
          disabled={disabled}
          onClick={() => onConfirm("no")}
        >
          No
        </button>
      </div>
    </div>
  );
}

export default function ChatPanel({
  token,
  threadId,
  onThreadId,
  messages,
  setMessages,
  pendingInterrupt,
  setPendingInterrupt,
  usualOrder,
  onToolResult,
  onOrderAction,
}) {
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const bottomRef = useRef(null);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, pendingInterrupt, sending]);

  const sendMessage = async (rawText) => {
    const text = rawText.trim();
    if (!text || sending) return;

    setInput("");
    setPendingInterrupt(null);
    setSending(true);

    const userMsgId = `u-${Date.now()}`;
    const assistantMsgId = `a-${Date.now() + 1}`;
    let sawInterrupt = false;

    setMessages((prev) => [
      ...prev,
      { id: userMsgId, role: "user", text },
      { id: assistantMsgId, role: "assistant", text: "", traces: [], streaming: true },
    ]);

    try {
      await streamChat({
        token,
        message: text,
        threadId,
        onEvent: (eventName, data) => {
          if (eventName === "thread" && data?.thread_id) {
            onThreadId(data.thread_id);
            return;
          }

          if (eventName === "tool_call") {
            const label = describeToolCall(data?.name, data?.args);
            setMessages((prev) =>
              prev.map((m) =>
                m.id === assistantMsgId
                  ? {
                      ...m,
                      traces: [...m.traces, { name: data?.name, label, done: false }],
                    }
                  : m
              )
            );
            return;
          }

          if (eventName === "tool_result") {
            setMessages((prev) =>
              prev.map((m) => {
                if (m.id !== assistantMsgId) return m;
                const traces = [...m.traces];
                const idx = traces.findIndex(
                  (t) => t.name === data?.name && !t.done
                );
                if (idx >= 0) {
                  traces[idx] = { ...traces[idx], done: true };
                }
                return { ...m, traces };
              })
            );
            // Refresh live cart after EVERY tool result.
            onToolResult();
            if (
              data?.name === "place_order" ||
              data?.name === "cancel_order" ||
              data?.name === "track_order"
            ) {
              onOrderAction();
            }
            return;
          }

          if (eventName === "interrupt") {
            sawInterrupt = true;
            setPendingInterrupt(data);
            return;
          }

          if (eventName === "message" && data?.content) {
            if (sawInterrupt) {
              return;
            }
            setMessages((prev) =>
              prev.map((m) =>
                m.id === assistantMsgId
                  ? {
                      ...m,
                      text: m.text ? `${m.text}\n${data.content}` : data.content,
                    }
                  : m
              )
            );
            return;
          }

          if (eventName === "error") {
            setMessages((prev) =>
              prev.map((m) =>
                m.id === assistantMsgId
                  ? {
                      ...m,
                      error: data?.message || "Something went wrong",
                      streaming: false,
                    }
                  : m
              )
            );
            return;
          }

          if (eventName === "done") {
            setMessages((prev) =>
              prev
                .map((m) =>
                  m.id === assistantMsgId ? { ...m, streaming: false } : m
                )
                .filter(
                  (m) =>
                    m.id !== assistantMsgId ||
                    m.text ||
                    m.error ||
                    m.traces.length > 0
                )
            );
          }
        },
      });
    } catch (err) {
      setMessages((prev) =>
        prev.map((m) =>
          m.id === assistantMsgId
            ? {
                ...m,
                error: err.message || "Could not reach the server",
                streaming: false,
              }
            : m
        )
      );
    } finally {
      setSending(false);
    }
  };

  const handleSubmit = (e) => {
    e.preventDefault();
    sendMessage(input);
  };

  return (
    <section className="panel chat-panel">
      <div className="panel-header">
        <h2>Genie Chat</h2>
        <span className="muted small">English &amp; Hinglish supported</span>
      </div>

      <div className="chat-scroll">
        {messages.length === 0 && !pendingInterrupt && (
          <div className="empty-chat">
            <p className="empty-title">What are you craving today?</p>
            <p className="muted">
              Ask in English or Hinglish. I will respect your diet and allergens.
            </p>
            <UsualCard
              usual={usualOrder}
              disabled={sending}
              onOrderUsual={(prompt) => sendMessage(prompt)}
            />
            <div className="quick-prompts">
              {QUICK_PROMPTS.map((prompt) => (
                <button
                  key={prompt}
                  type="button"
                  className="chip"
                  onClick={() => sendMessage(prompt)}
                >
                  {prompt}
                </button>
              ))}
            </div>
          </div>
        )}

        {messages.map((msg) =>
          msg.role === "status" ? (
            <div key={msg.id} className="status-update-row">
              <span className="status-update-pill">
                <span className="trace-dot" />
                {msg.text}
              </span>
            </div>
          ) : (
            <div key={msg.id} className={`msg-row ${msg.role}`}>
              {msg.role === "assistant" && msg.traces?.length > 0 && (
                <div className="trace-list">
                  {msg.traces.map((trace, i) => (
                    <div
                      key={`${msg.id}-trace-${i}`}
                      className={`trace-pill ${trace.done ? "done" : "running"}`}
                    >
                      <span className="trace-dot" />
                      <span>{trace.label}</span>
                    </div>
                  ))}
                </div>
              )}

              {(msg.text || msg.streaming || msg.error) && (
                <div className={`bubble ${msg.role} ${msg.error ? "error" : ""}`}>
                  {msg.error ? (
                    msg.error
                  ) : msg.text ? (
                    msg.role === "assistant" ? (
                      <div className="bubble-text markdown-body">
                        <ReactMarkdown skipHtml>{msg.text}</ReactMarkdown>
                      </div>
                    ) : (
                      <div className="bubble-text">{msg.text}</div>
                    )
                  ) : (
                    <span className="typing">Thinking...</span>
                  )}
                </div>
              )}
            </div>
          )
        )}

        {pendingInterrupt && (
          <PreviewCard
            interrupt={pendingInterrupt}
            disabled={sending}
            onConfirm={(reply) => sendMessage(reply)}
          />
        )}

        <div ref={bottomRef} />
      </div>

      <form className="chat-input-bar" onSubmit={handleSubmit}>
        <input
          type="text"
          value={input}
          onChange={(e) => setInput(e.target.value)}
          placeholder={
            pendingInterrupt
              ? "Click Yes / No above, or type a reply..."
              : 'Try: "kuch spicy veg lao under 300"'
          }
          disabled={sending}
        />
        <button
          type="submit"
          className="btn primary"
          disabled={sending || !input.trim()}
        >
          {sending ? "..." : "Send"}
        </button>
      </form>
    </section>
  );
}
