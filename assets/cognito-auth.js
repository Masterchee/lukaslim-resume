/*
 * Amazon Cognito sign-in for lukaslim.com (Managed Login + Authorization Code flow with PKCE).
 * Shared by the homepage demo and /insights/. No SDK, no client secret, no passwords handled here.
 *
 * Fill in the three values in COGNITO_CONFIG after creating the user pool (see insights-backend/SETUP-GUIDE.md).
 */
const COGNITO_CONFIG = {
  // Cognito > User pools > your pool > Branding > Domain  (no trailing slash)
  domain: "https://lukaslim-auth.auth.ap-southeast-1.amazoncognito.com",
  // Cognito > User pools > your pool > App clients > your SPA client > Client ID
  clientId: "3tastgpoaimdd39f3om906ovhr",
  scopes: "openid email profile",
};

const CognitoAuth = (() => {
  const STORE = window.sessionStorage; // cleared when the tab closes
  const K = { tokens: "ll_tokens", verifier: "ll_pkce_verifier", state: "ll_oauth_state" };

  // The callback/sign-out URL is the current page (e.g. https://lukaslim.com/ or https://lukaslim.com/insights/).
  // Every page that uses this must be listed in the app client's Allowed callback URLs and Allowed sign-out URLs.
  const pageUrl = () => window.location.origin + window.location.pathname;

  const b64url = (bytes) =>
    btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

  const randomString = (len = 64) => b64url(crypto.getRandomValues(new Uint8Array(len))).slice(0, len);

  async function pkceChallenge(verifier) {
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
    return b64url(digest);
  }

  function decodeJwt(token) {
    try {
      const payload = token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
      return JSON.parse(decodeURIComponent(escape(atob(payload))));
    } catch {
      return null;
    }
  }

  function isConfigured() {
    return !COGNITO_CONFIG.domain.includes("REPLACE") && !COGNITO_CONFIG.clientId.includes("REPLACE");
  }

  async function redirectToLogin(screen = "login") {
    if (!isConfigured()) throw new Error("Cognito is not configured yet. Fill in COGNITO_CONFIG in /assets/cognito-auth.js.");
    const verifier = randomString(64);
    const state = randomString(32);
    STORE.setItem(K.verifier, verifier);
    STORE.setItem(K.state, state);
    const params = new URLSearchParams({
      response_type: "code",
      client_id: COGNITO_CONFIG.clientId,
      redirect_uri: pageUrl(),
      scope: COGNITO_CONFIG.scopes,
      state,
      code_challenge_method: "S256",
      code_challenge: await pkceChallenge(verifier),
    });
    // "signup" opens the sign-up form directly; "login" opens sign-in (which also links to sign-up).
    const path = screen === "signup" ? "/signup" : "/oauth2/authorize";
    window.location.assign(`${COGNITO_CONFIG.domain}${path}?${params}`);
  }

  // Call once on page load. Exchanges ?code= for tokens if we just came back from Cognito.
  async function handleRedirect() {
    const url = new URL(window.location.href);
    const code = url.searchParams.get("code");
    const error = url.searchParams.get("error");
    const errorDescription = url.searchParams.get("error_description");
    const returnedState = url.searchParams.get("state");
    if (!code && !error) return false;

    // Remove OAuth params from the address bar whatever happens next.
    ["code", "state", "error", "error_description"].forEach((p) => url.searchParams.delete(p));
    window.history.replaceState({}, document.title, url.pathname + url.search + url.hash);

    const expectedState = STORE.getItem(K.state);
    const verifier = STORE.getItem(K.verifier);
    STORE.removeItem(K.state);
    STORE.removeItem(K.verifier);

    if (error) throw new Error(errorDescription || error);
    // Protects against forged sign-in redirects (CSRF).
    if (!expectedState || returnedState !== expectedState || !verifier) {
      throw new Error("Sign-in state mismatch. Please try signing in again.");
    }

    const res = await fetch(`${COGNITO_CONFIG.domain}/oauth2/token`, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        grant_type: "authorization_code",
        client_id: COGNITO_CONFIG.clientId,
        code,
        redirect_uri: pageUrl(),
        code_verifier: verifier,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error_description || data.error || "Token exchange failed");

    STORE.setItem(
      K.tokens,
      JSON.stringify({ id_token: data.id_token, access_token: data.access_token, expires_at: Date.now() + data.expires_in * 1000 })
    );
    return true;
  }

  function getTokens() {
    try {
      const t = JSON.parse(STORE.getItem(K.tokens));
      if (!t || Date.now() > t.expires_at - 30_000) return null; // expired (1 hour by default)
      return t;
    } catch {
      return null;
    }
  }

  // Claims are decoded for display only. The backend (API Gateway JWT authorizer) does the real verification.
  function getUser() {
    const t = getTokens();
    if (!t) return null;
    const c = decodeJwt(t.id_token) || {};
    return { sub: c.sub, email: c.email, name: c.name || c.email, expiresAt: new Date(t.expires_at) };
  }

  // Use as: fetch(url, { headers: { Authorization: CognitoAuth.authHeader() } })
  const authHeader = () => {
    const t = getTokens();
    return t ? `Bearer ${t.id_token}` : "";
  };

  function logout() {
    STORE.removeItem(K.tokens);
    if (!isConfigured()) return window.location.reload();
    const params = new URLSearchParams({ client_id: COGNITO_CONFIG.clientId, logout_uri: pageUrl() });
    window.location.assign(`${COGNITO_CONFIG.domain}/logout?${params}`);
  }

  return { isConfigured, redirectToLogin, handleRedirect, getUser, getTokens, authHeader, logout };
})();
