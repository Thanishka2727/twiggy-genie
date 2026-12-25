import { useState } from "react";
import { clearCart, updateCartItem } from "../api.js";

export default function CartPanel({ token, cart, onRefresh }) {
  const [busyId, setBusyId] = useState(null);
  const [error, setError] = useState("");

  const items = cart?.items || [];
  const restaurant = cart?.restaurant;

  const handleQtyChange = async (dishId, nextQty) => {
    setError("");
    setBusyId(dishId);
    try {
      await updateCartItem(token, dishId, nextQty);
      await onRefresh();
    } catch (err) {
      setError(err.message || "Could not update cart");
    } finally {
      setBusyId(null);
    }
  };

  const handleClear = async () => {
    setError("");
    setBusyId("__all__");
    try {
      await clearCart(token);
      await onRefresh();
    } catch (err) {
      setError(err.message || "Could not clear cart");
    } finally {
      setBusyId(null);
    }
  };

  return (
    <section className="panel">
      <div className="panel-header">
        <h2>Cart {cart?.item_count > 0 ? `(${cart.item_count})` : ""}</h2>
        {items.length > 0 && (
          <button
            type="button"
            className="btn text-danger"
            disabled={busyId === "__all__"}
            onClick={handleClear}
          >
            Clear
          </button>
        )}
      </div>

      {error && <div className="alert error small">{error}</div>}

      {items.length === 0 ? (
        <p className="muted empty-state">Your cart is empty.</p>
      ) : (
        <>
          {restaurant && (
            <div className="cart-restaurant">
              <strong>{restaurant.name}</strong>
              <span className="muted small">
                {restaurant.city} · {restaurant.cuisine}
              </span>
              {cart.is_open_now === false && (
                <div className="alert warning small">
                  {cart.closed_reason || "Restaurant is currently closed."}
                </div>
              )}
            </div>
          )}

          <ul className="cart-list">
            {items.map((item) => (
              <li key={item.dish_id} className="cart-item">
                <div className="cart-item-info">
                  <span className="cart-item-name">{item.name}</span>
                  <span className="muted small">₹{item.unit_price} each</span>
                </div>
                <div className="qty-controls">
                  <button
                    type="button"
                    disabled={busyId === item.dish_id}
                    onClick={() => handleQtyChange(item.dish_id, item.quantity - 1)}
                    aria-label={`Decrease quantity of ${item.name}`}
                  >
                    −
                  </button>
                  <span>{item.quantity}</span>
                  <button
                    type="button"
                    disabled={busyId === item.dish_id}
                    onClick={() => handleQtyChange(item.dish_id, item.quantity + 1)}
                    aria-label={`Increase quantity of ${item.name}`}
                  >
                    +
                  </button>
                </div>
                <strong className="cart-line-total">₹{item.line_total}</strong>
              </li>
            ))}
          </ul>

          <div className="cart-footer">
            <span>Total (COD)</span>
            <strong>₹{cart.total}</strong>
          </div>
          {cart.total > 2000 && (
            <p className="muted small high-value-note">
              Orders above ₹2000 require a second confirmation.
            </p>
          )}
        </>
      )}
    </section>
  );
}
