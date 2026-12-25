import { useCallback, useEffect, useRef, useState } from "react";
import {
  getCart,
  getOrders,
  getProfile,
  getUsualOrder,
  subscribeOrderEvents,
} from "./api.js";
import AuthForm from "./components/AuthForm.jsx";
import CartPanel from "./components/CartPanel.jsx";
import ChatPanel from "./components/ChatPanel.jsx";
import OrdersPanel from "./components/OrdersPanel.jsx";
import ProfilePanel from "./components/ProfilePanel.jsx";

const TOKEN_KEY = "twiggy_genie_token";
const ORDERS_POLL_MS = 10000;

export default function App() {
  const [token, setToken] = useState(() => localStorage.getItem(TOKEN_KEY) || "");
  const [user, setUser] = useState(null);
  const [loadingSession, setLoadingSession] = useState(Boolean(token));

  const [cart, setCart] = useState({ items: [], item_count: 0, total: 0 });
  const [orders, setOrders] = useState([]);
  const [usualOrder, setUsualOrder] = useState(null);

  const [threadId, setThreadId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [pendingInterrupt, setPendingInterrupt] = useState(null);

  const [activeTab, setActiveTab] = useState("chat");
  const [sideTab, setSideTab] = useState("cart");
  const seenEventKeysRef = useRef(new Set());

  const handleLogout = useCallback(() => {
    localStorage.removeItem(TOKEN_KEY);
    setToken("");
    setUser(null);
    setCart({ items: [], item_count: 0, total: 0 });
    setOrders([]);
    setUsualOrder(null);
    setThreadId(null);
    setMessages([]);
    setPendingInterrupt(null);
    seenEventKeysRef.current.clear();
    setActiveTab("chat");
  }, []);

  const refreshCart = useCallback(async () => {
    if (!token) return;
    try {
      const data = await getCart(token);
      setCart(data);
    } catch (err) {
      if (err.status === 401) handleLogout();
    }
  }, [token, handleLogout]);

  const refreshOrders = useCallback(async () => {
    if (!token) return;
    try {
      const data = await getOrders(token);
      setOrders(data.orders || []);
    } catch (err) {
      if (err.status === 401) handleLogout();
    }
  }, [token, handleLogout]);

  const refreshUsualOrder = useCallback(async () => {
    if (!token) return;
    try {
      const data = await getUsualOrder(token);
      setUsualOrder(data);
    } catch (err) {
      if (err.status === 401) handleLogout();
    }
  }, [token, handleLogout]);

  useEffect(() => {
    if (!token) {
      setLoadingSession(false);
      return;
    }

    let cancelled = false;
    setLoadingSession(true);

    Promise.all([getProfile(token), getCart(token), getOrders(token), getUsualOrder(token)])
      .then(([profileData, cartData, ordersData, usualData]) => {
        if (cancelled) return;
        setUser(profileData);
        setCart(cartData);
        setOrders(ordersData.orders || []);
        setUsualOrder(usualData);
      })
      .catch((err) => {
        if (cancelled) return;
        if (err.status === 401) {
          handleLogout();
        }
      })
      .finally(() => {
        if (!cancelled) setLoadingSession(false);
      });

    return () => {
      cancelled = true;
    };
  }, [token, handleLogout]);

  // Live order status tracking via GET /orders/events (SSE with Bearer token via fetch).
  useEffect(() => {
    if (!token || !user) return;
    let active = true;
    let controller = null;
    let retryTimer = null;

    const connect = async () => {
      if (!active) return;
      controller = new AbortController();
      try {
        await subscribeOrderEvents({
          token,
          signal: controller.signal,
          onEvent: (eventName, data) => {
            if (eventName !== "order_status" || !data?.order_id) return;
            const key = `${data.order_id}:${data.status}`;
            if (!seenEventKeysRef.current.has(key)) {
              seenEventKeysRef.current.add(key);
              const text =
                data.message || `Order #${data.order_id} is now ${data.status}.`;
              setMessages((prev) => [
                ...prev,
                { id: `status-${data.order_id}-${data.status}`, role: "status", text },
              ]);
            }
            refreshOrders();
            if (data.status === "CANCELLED") {
              refreshUsualOrder();
            }
          },
        });
      } catch (err) {
        if (err?.status === 401) {
          handleLogout();
          return;
        }
      }
      if (active) {
        retryTimer = setTimeout(connect, 3000);
      }
    };

    connect();

    return () => {
      active = false;
      if (retryTimer) clearTimeout(retryTimer);
      if (controller) controller.abort();
    };
  }, [token, user, refreshOrders, refreshUsualOrder, handleLogout]);

  // Fallback poll every 10 seconds while logged in.
  useEffect(() => {
    if (!token || !user) return;
    const timer = setInterval(() => {
      refreshOrders();
    }, ORDERS_POLL_MS);
    return () => clearInterval(timer);
  }, [token, user, refreshOrders]);

  const handleAuthSuccess = (nextToken, nextUser) => {
    localStorage.setItem(TOKEN_KEY, nextToken);
    setToken(nextToken);
    setUser(nextUser);
    setThreadId(null);
    setMessages([]);
    setPendingInterrupt(null);
    seenEventKeysRef.current.clear();
    setActiveTab("chat");
  };

  const handleNewChat = () => {
    setThreadId(null);
    setMessages([]);
    setPendingInterrupt(null);
    setActiveTab("chat");
    refreshUsualOrder();
  };

  if (loadingSession) {
    return (
      <div className="auth-shell">
        <div className="muted">Loading Twiggy Genie...</div>
      </div>
    );
  }

  if (!token || !user) {
    return <AuthForm onAuthSuccess={handleAuthSuccess} />;
  }

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="topbar-left">
          <div className="brand-badge small">TG</div>
          <div>
            <strong>Twiggy Genie</strong>
            <div className="muted tiny">
              {user.city || "Set city"} · {user.diet}
            </div>
          </div>
        </div>
        <div className="topbar-actions">
          <button type="button" className="btn secondary small" onClick={handleNewChat}>
            New chat
          </button>
          <button type="button" className="btn ghost small" onClick={handleLogout}>
            Sign out
          </button>
        </div>
      </header>

      <nav className="mobile-tabs" aria-label="Sections">
        <button
          type="button"
          className={activeTab === "chat" ? "active" : ""}
          onClick={() => setActiveTab("chat")}
        >
          Chat
        </button>
        <button
          type="button"
          className={activeTab === "cart" ? "active" : ""}
          onClick={() => setActiveTab("cart")}
        >
          Cart{cart.item_count > 0 ? ` (${cart.item_count})` : ""}
        </button>
        <button
          type="button"
          className={activeTab === "orders" ? "active" : ""}
          onClick={() => setActiveTab("orders")}
        >
          Orders
        </button>
        <button
          type="button"
          className={activeTab === "profile" ? "active" : ""}
          onClick={() => setActiveTab("profile")}
        >
          Profile
        </button>
      </nav>

      <main className="workspace">
        <div className={`workspace-chat ${activeTab === "chat" ? "mobile-show" : ""}`}>
          <ChatPanel
            token={token}
            threadId={threadId}
            onThreadId={setThreadId}
            messages={messages}
            setMessages={setMessages}
            pendingInterrupt={pendingInterrupt}
            setPendingInterrupt={setPendingInterrupt}
            usualOrder={usualOrder}
            onToolResult={refreshCart}
            onOrderAction={() => {
              refreshOrders();
              refreshUsualOrder();
            }}
          />
        </div>

        <aside className={`workspace-side ${activeTab !== "chat" ? "mobile-show" : ""}`}>
          <div className="desktop-side-tabs">
            <button
              type="button"
              className={sideTab === "cart" ? "active" : ""}
              onClick={() => setSideTab("cart")}
            >
              Cart{cart.item_count > 0 ? ` (${cart.item_count})` : ""}
            </button>
            <button
              type="button"
              className={sideTab === "orders" ? "active" : ""}
              onClick={() => setSideTab("orders")}
            >
              Orders{orders.length > 0 ? ` (${orders.length})` : ""}
            </button>
            <button
              type="button"
              className={sideTab === "profile" ? "active" : ""}
              onClick={() => setSideTab("profile")}
            >
              Profile
            </button>
          </div>

          <div
            className={`side-pane ${activeTab === "cart" ? "mobile-active" : ""} ${
              sideTab === "cart" ? "desktop-active" : ""
            }`}
          >
            <CartPanel token={token} cart={cart} onRefresh={refreshCart} />
          </div>
          <div
            className={`side-pane ${activeTab === "orders" ? "mobile-active" : ""} ${
              sideTab === "orders" ? "desktop-active" : ""
            }`}
          >
            <OrdersPanel token={token} orders={orders} onRefresh={refreshOrders} />
          </div>
          <div
            className={`side-pane ${activeTab === "profile" ? "mobile-active" : ""} ${
              sideTab === "profile" ? "desktop-active" : ""
            }`}
          >
            <ProfilePanel
              token={token}
              user={user}
              onUserUpdated={(updated) => {
                setUser(updated);
                refreshCart();
                refreshUsualOrder();
              }}
            />
          </div>
        </aside>
      </main>
    </div>
  );
}
