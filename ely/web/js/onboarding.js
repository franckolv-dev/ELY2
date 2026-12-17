// Assistant de premier lancement : choisir le modèle d'Ely sans ouvrir le fichier .env.
import { html, useEffect, useState } from "/static/vendor/preact-htm.js";
import { get, post, put } from "/static/js/api.js";
import { serverText, t } from "/static/js/i18n.js";
import { PROVIDERS, toast } from "/static/js/util.js";

// pages des clés d'API, vérifiées le 29/11/2026 dans la documentation de chaque fournisseur
const KEY_PAGES = {
  anthropic: "https://platform.claude.com/settings/keys",
  openai: "https://platform.openai.com/api-keys",
  gemini: "https://aistudio.google.com/apikey",
  mistral: "https://console.mistral.ai/api-keys",
  deepseek: "https://platform.deepseek.com/api_keys",
  openrouter: "https://openrouter.ai/keys",
};
const RECOMMENDED = ["google/gemma-4-26b-a4b", "qwen/qwen3.5-9b"];

// Clé d'API : vérifiée par le fournisseur avant d'être écrite dans le .env, et seulement sur la machine d'Ely.
export function KeyForm({ providers, local, localUrl, onSaved }) {
  const [provider, setProvider] = useState(providers[0]?.name || "anthropic");
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  if (!local) return html`<p class="desc">${t("key.remote", { url: localUrl })}</p>`;
  const save = async (e) => {
    e.preventDefault();
    setBusy(true); setError("");
    try { const r = await post("/api/admin/setup/key", { provider, key }); setKey(""); await onSaved(r); }
    catch (err) { setError(err.message); }
    setBusy(false);
  };
  const page = KEY_PAGES[provider];
  return html`<form class="key-form" onSubmit=${save}>
    <div class="row">
      <select class="input" name="provider" aria-label=${t("key.provider")} value=${provider}
        onChange=${(e) => { setProvider(e.target.value); setError(""); }}>
        ${providers.map((p) => html`<option value=${p.name}>${PROVIDERS[p.name] || p.name}${p.name === "anthropic" ? ` (${t("key.recommended")})` : ""}${p.set ? ` · ${t("key.set")}` : ""}</option>`)}
      </select>
      <input class="input grow" name="key" type="password" autocomplete="off" spellcheck="false" aria-label=${t("key.label")}
        placeholder=${t("key.placeholder")} value=${key} onInput=${(e) => setKey(e.target.value)} />
      <button class="btn primary key-save" type="submit" disabled=${busy || !key.trim()}>${busy ? t("gpt.checking") : t("key.save")}</button>
    </div>
    ${error ? html`<p class="key-error">${error}</p>` : null}
    ${page ? html`<a class="link-btn" href=${page} target="_blank" rel="noopener noreferrer">${t("key.where")}</a>` : null}
  </form>`;
}

export function Onboarding({ me, onReady, onLater }) {
  const [st, setSt] = useState(null);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const load = () => get("/api/admin/setup").then((s) => { setSt(s); return s; });
  useEffect(() => { load().catch((e) => setError(e.message)); }, []);

  // « Ely est prête » seulement après une vraie réponse du modèle (une clé sans crédit est acceptée par le fournisseur)
  const check = async () => {
    setBusy("test"); setError("");
    const r = await post("/api/admin/setup/test");
    if (r.ok) { toast(t("onb.ready")); onReady(); return; }
    setError(t("onb.testFailed", { e: serverText(r.error) })); setBusy("");
  };
  const act = (name, fn) => async () => {
    setBusy(name); setError("");
    try { await fn(); } catch (e) { setError(e.message); setBusy(""); }
  };
  const recheck = act("lm", async () => {
    await post("/api/admin/models/refresh");
    const s = await load();
    if (s.model) await check(); else setBusy("");
  });

  if (!st) return html`<div class="onboarding">${error ? html`<p class="onb-error">${error}</p>` : html`<div class="spinner"></div>`}</div>`;
  const lm = st.lmstudio;
  const lmBody = !lm.reachable ? html`<p class="desc">${t("onb.lmSteps")}</p>`
    : !lm.llms.length ? html`<p class="desc">${t("onb.lmNoModel", { models: RECOMMENDED.join(", ") })}</p>`
    : html`<p class="desc">${t("onb.lmPick", { models: RECOMMENDED.join(", ") })}</p>
      <div class="list">${lm.llms.map((ref) => html`<div class="list-item center" key=${ref}><div class="grow"><code>${ref.split(":").slice(1).join(":")}</code></div>
        <button class="btn small" disabled=${!!busy} onClick=${act("lm", async () => { await put("/api/admin/models", { main: ref }); await check(); })}>${t("onb.use")}</button></div>`)}</div>`;
  return html`<div class="onboarding">
    <h1>${t("onb.title", { name: me.name || "" })}</h1>
    <p class="sub">${t("onb.sub")}</p>
    ${error ? html`<p class="onb-error">${error}</p>` : null}
    <section class="onb-card">
      <h2>${t("onb.lmTitle")}</h2>
      ${lmBody}
      ${!lm.llms.length || !lm.reachable ? html`<div><button class="btn" disabled=${!!busy} onClick=${recheck}>${busy === "lm" ? t("gpt.checking") : t("onb.recheck")}</button></div>` : null}
      <p class="meta-text">${t("onb.lmNote")}</p>
    </section>
    <section class="onb-card">
      <h2>${t("onb.gptTitle")}</h2>
      ${st.chatgpt.codex_file ? html`<p class="desc">${t("onb.gptFound")}</p>`
        : html`<ol class="desc"><li>${t("gpt.step1")}</li><li>${t("gpt.step2")}</li></ol>`}
      <div><button class="btn" disabled=${!!busy} onClick=${act("gpt", async () => { await post("/api/admin/chatgpt", { auth_json: "" }); await check(); })}>${busy === "gpt" ? t("gpt.checking") : t("onb.gptImport")}</button></div>
    </section>
    <section class="onb-card">
      <h2>${t("onb.keyTitle")}</h2>
      <${KeyForm} providers=${st.providers} local=${st.local} localUrl=${st.local_url} onSaved=${check} />
    </section>
    ${busy === "test" ? html`<p class="meta-text">${t("onb.testing")}</p>` : null}
    <div class="onb-later"><button class="link-btn" onClick=${onLater}>${t("onb.later")}</button></div>
  </div>`;
}
