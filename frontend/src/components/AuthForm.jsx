import { useState } from "react";
import { ALLERGENS, CITIES, DIETS, login, signup } from "../api.js";

export default function AuthForm({ onAuthSuccess }) {
  const [mode, setMode] = useState("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [address, setAddress] = useState("");
  const [city, setCity] = useState("Bengaluru");
  const [diet, setDiet] = useState("veg");
  const [allergens, setAllergens] = useState([]);
  const [budget, setBudget] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  const toggleAllergen = (value) => {
    setAllergens((prev) =>
      prev.includes(value) ? prev.filter((item) => item !== value) : [...prev, value]
    );
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError("");
    setLoading(true);
    try {
      const data =
        mode === "login"
          ? await login({ email, password })
          : await signup({
              email,
              password,
              address: address.trim() || null,
              city,
              diet,
              allergens,
              budget: budget === "" ? null : Number(budget),
            });
      onAuthSuccess(data.token, data.user);
    } catch (err) {
      setError(err.message || "Authentication failed");
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="auth-shell">
      <div className="auth-card">
        <div className="brand-row">
          <div className="brand-badge">TG</div>
          <div>
            <h1>Twiggy Genie</h1>
            <p className="muted">Order food by chatting — safe, fast, and smart.</p>
          </div>
        </div>

        <div className="segmented" role="tablist">
          <button
            type="button"
            className={mode === "login" ? "active" : ""}
            onClick={() => {
              setMode("login");
              setError("");
            }}
          >
            Login
          </button>
          <button
            type="button"
            className={mode === "signup" ? "active" : ""}
            onClick={() => {
              setMode("signup");
              setError("");
            }}
          >
            Sign up
          </button>
        </div>

        <form onSubmit={handleSubmit} className="stack-form">
          <label>
            Email
            <input
              type="email"
              required
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="you@example.com"
              autoComplete="email"
            />
          </label>

          <label>
            Password
            <input
              type="password"
              required
              minLength={mode === "signup" ? 8 : 1}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder={mode === "signup" ? "At least 8 characters" : "Your password"}
              autoComplete={mode === "signup" ? "new-password" : "current-password"}
            />
          </label>

          {mode === "signup" && (
            <>
              <div className="form-grid">
                <label>
                  City
                  <select value={city} onChange={(e) => setCity(e.target.value)}>
                    {CITIES.map((c) => (
                      <option key={c} value={c}>
                        {c}
                      </option>
                    ))}
                  </select>
                </label>

                <label>
                  Diet
                  <select value={diet} onChange={(e) => setDiet(e.target.value)}>
                    {DIETS.map((d) => (
                      <option key={d.value} value={d.value}>
                        {d.label}
                      </option>
                    ))}
                  </select>
                </label>
              </div>

              <label>
                Delivery address
                <input
                  type="text"
                  value={address}
                  onChange={(e) => setAddress(e.target.value)}
                  placeholder="Street, area, landmark"
                />
              </label>

              <label>
                Default budget (₹, optional)
                <input
                  type="number"
                  min="0"
                  value={budget}
                  onChange={(e) => setBudget(e.target.value)}
                  placeholder="e.g. 400"
                />
              </label>

              <fieldset className="chip-fieldset">
                <legend>Allergens to block</legend>
                <div className="chip-group">
                  {ALLERGENS.map((item) => {
                    const checked = allergens.includes(item.value);
                    return (
                      <button
                        key={item.value}
                        type="button"
                        className={`chip ${checked ? "selected" : ""}`}
                        onClick={() => toggleAllergen(item.value)}
                      >
                        {item.label}
                      </button>
                    );
                  })}
                </div>
              </fieldset>
            </>
          )}

          {error && <div className="alert error">{error}</div>}

          <button type="submit" className="btn primary full" disabled={loading}>
            {loading ? "Please wait..." : mode === "login" ? "Login" : "Create account"}
          </button>
        </form>
      </div>
    </div>
  );
}
