"use client";

import { useCallback, useEffect, useState } from "react";

import {
  ApiFailure,
  deleteCustomEndpoint,
  getLlmSettings,
  listProviderModels,
  setCustomEndpoint,
  updateLlmSettings,
  type Credential,
  type LlmSettings,
} from "@/lib/api";

/**
 * The tenant's model: primary, optional fallback, and one custom endpoint
 * (2026-12-25). Saved provider keys live in the "Your own model keys" card above;
 * this card picks which of them answers and with which model.
 *
 * "Load models" calls our API, which decrypts the saved key server-side and asks
 * the provider for its list — the key never returns to the browser. The model id
 * is a text input with a datalist of those ids, so a provider whose /models list
 * is missing a model can still be driven by typing the id.
 */

type Props = {
  credentials: Credential[];
  onChanged?: () => void | Promise<void>;
};

const PROVIDER_LABELS: Record<string, string> = {
  ollama_cloud: "Ollama Cloud",
  deepseek: "DeepSeek",
  openai: "OpenAI",
  anthropic: "Anthropic",
  custom: "Custom endpoint",
};

function label(provider: string): string {
  return PROVIDER_LABELS[provider] ?? provider;
}

function describe(failure: unknown): string {
  if (failure instanceof ApiFailure) return `${failure.code}: ${failure.message}`;
  return "Could not reach the server.";
}

export default function ModelSettingsCard({ credentials, onChanged }: Props) {
  const [llm, setLlm] = useState<LlmSettings | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const [primaryProvider, setPrimaryProvider] = useState("");
  const [primaryModel, setPrimaryModel] = useState("");
  const [fallbackProvider, setFallbackProvider] = useState("");
  const [fallbackModel, setFallbackModel] = useState("");
  const [primaryModels, setPrimaryModels] = useState<string[]>([]);
  const [fallbackModels, setFallbackModels] = useState<string[]>([]);
  const [loadingModels, setLoadingModels] = useState<"primary" | "fallback" | null>(null);

  const [customName, setCustomName] = useState("");
  const [customBase, setCustomBase] = useState("");
  const [customProtocol, setCustomProtocol] = useState("openai");
  const [customKey, setCustomKey] = useState("");
  const [customBusy, setCustomBusy] = useState(false);

  const apply = useCallback((next: LlmSettings) => {
    setLlm(next);
    setPrimaryProvider(next.primary?.provider ?? "");
    setPrimaryModel(next.primary?.model ?? "");
    setFallbackProvider(next.fallback?.provider ?? "");
    setFallbackModel(next.fallback?.model ?? "");
    setCustomName(next.custom?.name ?? "");
    setCustomBase(next.custom?.base_url ?? "");
    setCustomProtocol(next.custom?.protocol ?? "openai");
  }, []);

  const load = useCallback(async () => {
    try {
      apply(await getLlmSettings());
    } catch (failure) {
      setError(describe(failure));
    }
  }, [apply]);

  useEffect(() => {
    void load();
  }, [load]);

  const customCredential = credentials.find((item) => item.provider === "custom");
  const savedProviders = Array.from(
    new Set([
      ...credentials.map((item) => item.provider).filter((name) => name !== "custom"),
      ...(llm?.custom ? ["custom"] : []),
    ]),
  );

  function providersFor(selected: string): string[] {
    return selected && !savedProviders.includes(selected)
      ? [...savedProviders, selected]
      : savedProviders;
  }

  async function loadModels(which: "primary" | "fallback") {
    const provider = which === "primary" ? primaryProvider : fallbackProvider;
    if (!provider) return;
    setLoadingModels(which);
    setError(null);
    setNotice(null);
    try {
      const result = await listProviderModels(provider);
      if (which === "primary") {
        setPrimaryModels(result.models);
        setNotice(`${result.models.length} models loaded from ${label(provider)}.`);
      } else {
        setFallbackModels(result.models);
        setNotice(`${result.models.length} models loaded from ${label(provider)}.`);
      }
    } catch (failure) {
      setError(describe(failure));
    } finally {
      setLoadingModels(null);
    }
  }

  async function saveModel(event: React.FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const primary = primaryProvider
        ? { provider: primaryProvider, model: primaryModel.trim() }
        : null;
      const fallback = fallbackProvider
        ? { provider: fallbackProvider, model: fallbackModel.trim() }
        : null;
      if (primary !== null && !primary.model) {
        setError("Choose or type a model id for the primary model.");
        return;
      }
      if (fallback !== null && !fallback.model) {
        setError("Choose or type a model id for the fallback model.");
        return;
      }
      const saved = await updateLlmSettings({ primary, fallback });
      apply(saved);
      setNotice(
        saved.primary
          ? `Primary model: ${label(saved.primary.provider)} · ${saved.primary.model}.`
          : "Using the platform default model.",
      );
    } catch (failure) {
      setError(describe(failure));
    } finally {
      setBusy(false);
    }
  }

  async function saveCustom(event: React.FormEvent) {
    event.preventDefault();
    setCustomBusy(true);
    setError(null);
    setNotice(null);
    try {
      const saved = await setCustomEndpoint({
        name: customName.trim(),
        base_url: customBase.trim(),
        protocol: customProtocol,
        ...(customKey.trim() ? { api_key: customKey.trim() } : {}),
      });
      setCustomKey("");
      apply(saved);
      setNotice("Custom endpoint saved.");
      if (onChanged) await onChanged();
    } catch (failure) {
      setError(describe(failure));
    } finally {
      setCustomBusy(false);
    }
  }

  async function removeCustom() {
    setCustomBusy(true);
    setError(null);
    setNotice(null);
    try {
      const saved = await deleteCustomEndpoint();
      apply(saved);
      setNotice("Custom endpoint removed.");
      if (onChanged) await onChanged();
    } catch (failure) {
      setError(describe(failure));
    } finally {
      setCustomBusy(false);
    }
  }

  if (!llm) {
    return (
      <section style={styles.card}>
        <h2 style={styles.h2}>Model</h2>
        <p style={styles.hint}>{error ?? "Loading…"}</p>
      </section>
    );
  }

  const customKeyHint = customCredential?.last4
    ? `•••• ${customCredential.last4} — leave blank to keep`
    : "Optional — some endpoints need none";

  return (
    <section style={styles.card}>
      <h2 style={styles.h2}>Model</h2>
      <p style={styles.hint}>
        Which model answers your visitors. With no primary chosen the platform&rsquo;s own
        model is used. A provider is only selectable once its key is saved in &ldquo;Your
        own model keys&rdquo; above.
      </p>

      {error ? <p style={styles.error}>{error}</p> : null}
      {notice ? <p style={styles.notice}>{notice}</p> : null}

      <form onSubmit={saveModel} style={styles.form}>
        <label style={styles.label}>
          Primary model
          <span style={styles.row}>
            <select
              value={primaryProvider}
              onChange={(event) => {
                setPrimaryProvider(event.target.value);
                setPrimaryModel("");
              }}
              style={{ ...styles.input, maxWidth: 190 }}
            >
              <option value="">
                Platform default ({label(llm.platform_default.provider)} ·{" "}
                {llm.platform_default.model})
              </option>
              {providersFor(primaryProvider).map((name) => (
                <option key={name} value={name}>
                  {label(name)}
                </option>
              ))}
            </select>
            {primaryProvider ? (
              <>
                <button
                  type="button"
                  disabled={loadingModels === "primary"}
                  onClick={() => void loadModels("primary")}
                  style={styles.smallButton}
                >
                  {loadingModels === "primary" ? "Loading…" : "Load models"}
                </button>
                <input
                  list="eva-primary-models"
                  value={primaryModel}
                  onChange={(event) => setPrimaryModel(event.target.value)}
                  placeholder="model id"
                  maxLength={200}
                  style={{ ...styles.input, maxWidth: 240 }}
                />
                <datalist id="eva-primary-models">
                  {primaryModels.map((id) => (
                    <option key={id} value={id} />
                  ))}
                </datalist>
              </>
            ) : null}
          </span>
        </label>

        <label style={styles.label}>
          Fallback model (optional)
          <span style={styles.row}>
            <select
              value={fallbackProvider}
              onChange={(event) => {
                setFallbackProvider(event.target.value);
                setFallbackModel("");
              }}
              style={{ ...styles.input, maxWidth: 190 }}
            >
              <option value="">None</option>
              {providersFor(fallbackProvider).map((name) => (
                <option key={name} value={name}>
                  {label(name)}
                </option>
              ))}
            </select>
            {fallbackProvider ? (
              <>
                <button
                  type="button"
                  disabled={loadingModels === "fallback"}
                  onClick={() => void loadModels("fallback")}
                  style={styles.smallButton}
                >
                  {loadingModels === "fallback" ? "Loading…" : "Load models"}
                </button>
                <input
                  list="eva-fallback-models"
                  value={fallbackModel}
                  onChange={(event) => setFallbackModel(event.target.value)}
                  placeholder="model id"
                  maxLength={200}
                  style={{ ...styles.input, maxWidth: 240 }}
                />
                <datalist id="eva-fallback-models">
                  {fallbackModels.map((id) => (
                    <option key={id} value={id} />
                  ))}
                </datalist>
              </>
            ) : null}
          </span>
          <span style={styles.hint}>
            Used only when the primary provider fails. With no fallback, a failing primary
            shows the &ldquo;trouble answering&rdquo; message and the handover form.
          </span>
        </label>

        <button type="submit" disabled={busy} style={styles.button}>
          {busy ? "Saving…" : "Save model"}
        </button>
      </form>

      <form onSubmit={saveCustom} style={styles.customBlock}>
        <h3 style={styles.h3}>Custom endpoint</h3>
        <p style={styles.hint}>
          One extra OpenAI- or Anthropic-compatible endpoint — a gateway, OpenRouter, Groq
          or your own deployment. The base URL must be a public https address.
        </p>
        <label style={styles.label}>
          Display name
          <input
            value={customName}
            onChange={(event) => setCustomName(event.target.value)}
            maxLength={60}
            placeholder="My gateway"
            style={styles.input}
          />
        </label>
        <label style={styles.label}>
          Protocol
          <select
            value={customProtocol}
            onChange={(event) => setCustomProtocol(event.target.value)}
            style={styles.input}
          >
            <option value="openai">OpenAI-compatible (chat/completions)</option>
            <option value="anthropic">Anthropic-compatible (/v1/messages)</option>
          </select>
        </label>
        <label style={styles.label}>
          Base URL
          <input
            value={customBase}
            onChange={(event) => setCustomBase(event.target.value)}
            placeholder="https://openrouter.ai/api/v1"
            maxLength={500}
            style={styles.input}
          />
        </label>
        <label style={styles.label}>
          API key (optional)
          <input
            type="password"
            value={customKey}
            onChange={(event) => setCustomKey(event.target.value)}
            placeholder={customKeyHint}
            autoComplete="off"
            maxLength={4096}
            style={styles.input}
          />
          <span style={styles.hint}>
            Write-only: only its last four characters are ever shown back. Leave blank to
            keep the saved key.
          </span>
        </label>
        <span style={styles.row}>
          <button type="submit" disabled={customBusy} style={styles.button}>
            {customBusy ? "Saving…" : "Save custom endpoint"}
          </button>
          {llm.custom ? (
            <button
              type="button"
              disabled={customBusy}
              onClick={() => void removeCustom()}
              style={styles.smallButton}
            >
              Remove custom endpoint
            </button>
          ) : null}
        </span>
      </form>
    </section>
  );
}

const styles: Record<string, React.CSSProperties> = {
  card: {
    border: "1px solid #e5e7eb",
    borderRadius: 8,
    padding: "1rem 1.25rem",
    marginBottom: "1.25rem",
  },
  h2: { fontSize: "1.05rem", margin: "0 0 0.5rem" },
  h3: { fontSize: "0.9rem", margin: "0 0 0.4rem" },
  hint: { color: "#6b7280", fontSize: "0.78rem" },
  form: { display: "flex", flexDirection: "column", gap: "0.9rem" },
  customBlock: {
    display: "flex",
    flexDirection: "column",
    gap: "0.75rem",
    marginTop: "1.5rem",
    borderTop: "1px solid #e5e7eb",
    paddingTop: "1rem",
  },
  label: { display: "flex", flexDirection: "column", fontSize: "0.82rem", color: "#374151", gap: "0.2rem" },
  row: { display: "flex", alignItems: "center", gap: "0.5rem", flexWrap: "wrap" },
  input: {
    padding: "0.4rem",
    border: "1px solid #d1d5db",
    borderRadius: 4,
    fontSize: "0.9rem",
    fontFamily: "inherit",
    maxWidth: 420,
  },
  button: {
    alignSelf: "flex-start",
    padding: "0.45rem 1rem",
    border: "1px solid #111827",
    background: "#111827",
    color: "#ffffff",
    borderRadius: 4,
    cursor: "pointer",
    fontSize: "0.9rem",
  },
  smallButton: {
    padding: "0.3rem 0.65rem",
    border: "1px solid #d1d5db",
    background: "#ffffff",
    borderRadius: 4,
    cursor: "pointer",
    fontSize: "0.78rem",
  },
  error: {
    color: "#991b1b",
    background: "#fee2e2",
    padding: "0.5rem 0.7rem",
    borderRadius: 4,
    fontSize: "0.85rem",
  },
  notice: {
    color: "#065f46",
    background: "#d1fae5",
    padding: "0.5rem 0.7rem",
    borderRadius: 4,
    fontSize: "0.85rem",
  },
};
