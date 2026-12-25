const API_URL = (import.meta.env.VITE_API_URL || "http://127.0.0.1:8000").replace(/\/+$/, "");

function parseErrorMessage(data, fallback) {
  if (!data) return fallback;
  if (typeof data === "string") return data;
  if (data.message) return data.message;
  if (typeof data.detail === "string") return data.detail;
  if (Array.isArray(data.detail) && data.detail.length > 0) {
    return data.detail.map((item) => item.msg || JSON.stringify(item)).join("; ");
  }
  return fallback;
}

async function request(path, { method = "GET", token, body } = {}) {
  const headers = {};
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }

  const res = await fetch(`${API_URL}${path}`, {
    method,
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });

  let data = null;
  try {
    data = await res.json();
  } catch {
    data = null;
  }

  if (!res.ok) {
    const err = new Error(parseErrorMessage(data, `Request failed (${res.status})`));
    err.status = res.status;
    err.code = data?.code;
    throw err;
  }
  return data;
}

export function signup(payload) {
  return request("/auth/signup", { method: "POST", body: payload });
}

export function login(payload) {
  return request("/auth/login", { method: "POST", body: payload });
}

export function getProfile(token) {
  return request("/profile", { token });
}

export function updateProfile(token, payload) {
  return request("/profile", { method: "PUT", token, body: payload });
}

export function getCart(token) {
  return request("/cart", { token });
}

export function updateCartItem(token, dishId, quantity) {
  return request(`/cart/items/${encodeURIComponent(dishId)}`, {
    method: "PUT",
    token,
    body: { quantity },
  });
}

export function clearCart(token) {
  return request("/cart", { method: "DELETE", token });
}

export function getOrders(token) {
  return request("/orders", { token });
}

export function getUsualOrder(token) {
  return request("/orders/usual", { token });
}

export function cancelOrder(token, orderId) {
  return request(`/orders/${orderId}/cancel`, { method: "POST", token });
}

/**
 * Subscribe to GET /orders/events using fetch() so the Bearer token can be sent.
 */
export async function subscribeOrderEvents({ token, onEvent, signal }) {
  const res = await fetch(`${API_URL}/orders/events`, {
    method: "GET",
    headers: {
      Accept: "text/event-stream",
      Authorization: `Bearer ${token}`,
    },
    signal,
  });

  if (!res.ok) {
    const err = new Error(`Order events stream failed (${res.status})`);
    err.status = res.status;
    throw err;
  }

  if (!res.body) {
    throw new Error("Order events stream body is unavailable");
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  const processBlock = (block) => {
    const lines = block.split(/\r?\n/);
    let eventName = "message";
    const dataLines = [];

    for (const line of lines) {
      if (line.startsWith(":")) continue; // keepalive comment
      if (line.startsWith("event:")) {
        eventName = line.slice(6).trim();
      } else if (line.startsWith("data:")) {
        dataLines.push(line.slice(5).trim());
      }
    }
    if (dataLines.length === 0) return;
    let parsed = dataLines.join("\n");
    try {
      parsed = JSON.parse(parsed);
    } catch {
      parsed = { message: parsed };
    }
    onEvent(eventName, parsed);
  };

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const blocks = buffer.split(/\r?\n\r?\n/);
    buffer = blocks.pop() || "";
    for (const block of blocks) {
      if (block.trim()) {
        processBlock(block);
      }
    }
  }
}

/**
 * Stream POST /chat using fetch() so we can attach the Bearer token header.
 * Dispatches parsed SSE events to `onEvent(eventName, data)`.
 */
export async function streamChat({ token, message, threadId, onEvent, signal }) {
  const payload = { message };
  if (threadId) {
    payload.thread_id = threadId;
  }

  const res = await fetch(`${API_URL}/chat`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Accept: "text/event-stream",
      Authorization: `Bearer ${token}`,
    },
    body: JSON.stringify(payload),
    signal,
  });

  if (!res.ok) {
    let errBody = null;
    try {
      errBody = await res.json();
    } catch {
      errBody = null;
    }
    const err = new Error(parseErrorMessage(errBody, `Chat failed (${res.status})`));
    err.status = res.status;
    throw err;
  }

  if (!res.body) {
    throw new Error("Streaming response body is unavailable");
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  const processBlock = (block) => {
    const lines = block.split(/\r?\n/);
    let eventName = "message";
    const dataLines = [];

    for (const line of lines) {
      if (line.startsWith("event:")) {
        eventName = line.slice(6).trim();
      } else if (line.startsWith("data:")) {
        dataLines.push(line.slice(5).trim());
      }
    }

    if (dataLines.length === 0) return;
    const rawData = dataLines.join("\n");
    let parsed = rawData;
    try {
      parsed = JSON.parse(rawData);
    } catch {
      parsed = { content: rawData };
    }
    onEvent(eventName, parsed);
  };

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    const blocks = buffer.split(/\r?\n\r?\n/);
    buffer = blocks.pop() || "";
    for (const block of blocks) {
      if (block.trim()) {
        processBlock(block);
      }
    }
  }

  if (buffer.trim()) {
    processBlock(buffer);
  }
}

export const CITIES = ["Bengaluru", "Chennai", "Delhi", "Hyderabad", "Mumbai", "Pune"];
export const DIETS = [
  { value: "veg", label: "Veg" },
  { value: "jain", label: "Jain" },
  { value: "eggetarian", label: "Eggetarian" },
  { value: "nonveg", label: "Non-veg" },
];
export const ALLERGENS = [
  { value: "dairy", label: "Dairy" },
  { value: "egg", label: "Egg" },
  { value: "gluten", label: "Gluten" },
  { value: "peanut", label: "Peanut" },
  { value: "shellfish", label: "Shellfish" },
  { value: "soy", label: "Soy" },
  { value: "tree_nut", label: "Tree nut" },
];

export function describeToolCall(name, args = {}) {
  switch (name) {
    case "search_restaurants": {
      const parts = [];
      if (args.dish_name) parts.push(`for "${args.dish_name}"`);
      else if (args.query) parts.push(`for "${args.query}"`);
      if (args.cuisine) parts.push(`(${args.cuisine})`);
      if (args.max_price != null) parts.push(`under ₹${args.max_price}`);
      if (args.city) parts.push(`in ${args.city}`);
      return `Searching restaurants${parts.length ? " " + parts.join(" ") : ""}...`;
    }
    case "get_menu":
      return `Checking menu for ${args.restaurant_id || "restaurant"}...`;
    case "add_to_cart":
      if (args.quantity === 0) return `Removing ${args.dish_id || "item"} from cart...`;
      if (args.replace) return `Updating quantity for ${args.dish_id || "item"} to ${args.quantity}...`;
      return `Adding ${args.quantity || 1} × ${args.dish_id || "item"} to cart...`;
    case "view_cart":
      return "Checking your cart...";
    case "preview_order":
      return "Preparing order preview...";
    case "place_order":
      return "Starting order confirmation...";
    case "track_order":
      return `Checking status of order #${args.order_id ?? ""}...`;
    case "cancel_order":
      return `Cancelling order #${args.order_id ?? ""}...`;
    case "get_usual_order":
      return "Checking your usual order...";
    default:
      return `Running ${name || "step"}...`;
  }
}
