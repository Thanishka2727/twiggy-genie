import { useState } from "react";
import { cancelOrder } from "../api.js";

const STATUS_LABELS = {
  PLACED: "Placed",
  ACCEPTED: "Accepted",
  PREPARING: "Preparing",
  OUT_FOR_DELIVERY: "Out for delivery",
  DELIVERED: "Delivered",
  CANCELLED: "Cancelled",
};

export default function OrdersPanel({ token, orders, onRefresh }) {
  const [busyId, setBusyId] = useState(null);
  const [error, setError] = useState("");

  const handleCancel = async (orderId) => {
    setError("");
    setBusyId(orderId);
    try {
      await cancelOrder(token, orderId);
      await onRefresh();
    } catch (err) {
      setError(err.message || "Could not cancel order");
    } finally {
      setBusyId(null);
    }
  };

  return (
    <section className="panel">
      <div className="panel-header">
        <h2>My Orders</h2>
        <span className="muted small">Auto-refreshes</span>
      </div>

      {error && <div className="alert error small">{error}</div>}

      {orders.length === 0 ? (
        <p className="muted empty-state">No orders yet.</p>
      ) : (
        <div className="orders-list">
          {orders.map((order) => (
            <article key={order.id} className="order-card">
              <div className="order-top">
                <div>
                  <strong>Order #{order.id}</strong>
                  <div className="muted small">
                    {order.restaurant?.name || order.restaurant?.id}
                  </div>
                </div>
                <span className={`status-pill status-${order.status.toLowerCase()}`}>
                  {STATUS_LABELS[order.status] || order.status}
                </span>
              </div>

              <ul className="order-items">
                {(order.items || []).map((item, idx) => (
                  <li key={`${order.id}-${item.dish_id}-${idx}`}>
                    <span>
                      {item.quantity} × {item.dish_name}
                    </span>
                    <span>₹{item.line_total}</span>
                  </li>
                ))}
              </ul>

              <div className="order-bottom">
                <strong>
                  ₹{order.total} <span className="muted small">({order.payment_method})</span>
                </strong>
                {order.cancellable && (
                  <button
                    type="button"
                    className="btn text-danger"
                    disabled={busyId === order.id}
                    onClick={() => handleCancel(order.id)}
                  >
                    {busyId === order.id ? "Cancelling..." : "Cancel"}
                  </button>
                )}
              </div>
            </article>
          ))}
        </div>
      )}
    </section>
  );
}
