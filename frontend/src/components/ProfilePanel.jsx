import { useEffect, useState } from "react";
import { ALLERGENS, CITIES, DIETS, updateProfile } from "../api.js";

export default function ProfilePanel({ token, user, onUserUpdated }) {
  const [address, setAddress] = useState(user?.address || "");
  const [city, setCity] = useState(user?.city || "Bengaluru");
  const [diet, setDiet] = useState(user?.diet || "veg");
  const [allergens, setAllergens] = useState(user?.allergens || []);
  const [budget, setBudget] = useState(user?.budget ?? "");
  const [saving, setSaving] = useState(false);
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    setAddress(user?.address || "");
    setCity(user?.city || "Bengaluru");
    setDiet(user?.diet || "veg");
    setAllergens(user?.allergens || []);
    setBudget(user?.budget ?? "");
  }, [user]);

  const toggleAllergen = (value) => {
    setAllergens((prev) =>
      prev.includes(value) ? prev.filter((item) => item !== value) : [...prev, value]
    );
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    setSaving(true);
    setStatus("");
    setError("");
    try {
      const updated = await updateProfile(token, {
        address: address.trim() || null,
        city,
        diet,
        allergens,
        budget: budget === "" ? null : Number(budget),
      });
      onUserUpdated(updated);
      setStatus("Profile saved.");
    } catch (err) {
      setError(err.message || "Could not save profile");
    } finally {
      setSaving(false);
    }
  };

  return (
    <section className="panel">
      <div className="panel-header">
        <h2>Profile</h2>
        <span className="muted small">{user?.email}</span>
      </div>

      <form onSubmit={handleSubmit} className="stack-form">
        <label>
          Delivery address
          <input
            type="text"
            value={address}
            onChange={(e) => setAddress(e.target.value)}
            placeholder="Street, area, landmark"
          />
        </label>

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
          Default budget (₹)
          <input
            type="number"
            min="0"
            value={budget}
            onChange={(e) => setBudget(e.target.value)}
            placeholder="Optional"
          />
        </label>

        <fieldset className="chip-fieldset">
          <legend>Allergens</legend>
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

        {error && <div className="alert error small">{error}</div>}
        {status && <div className="alert success small">{status}</div>}

        <button type="submit" className="btn primary full" disabled={saving}>
          {saving ? "Saving..." : "Save profile"}
        </button>
      </form>
    </section>
  );
}
