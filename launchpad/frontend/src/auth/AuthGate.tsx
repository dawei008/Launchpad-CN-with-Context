import {
  type FormEvent,
  type ReactNode,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useTranslation } from "react-i18next";

import { Icon } from "../components/Icon";
import {
  type AgentPermission,
  api,
  ApiError,
  AUTH_ACCESS_REFUSED_EVENT,
  AUTH_UNAUTHORIZED_EVENT,
  type AuthLoginResult,
  type AuthStatus,
} from "../lib/api";
import { V2AuthFrame, V2AuthLoading } from "../v2/AuthFrame";
import { ApplyForAccount } from "./ApplyForAccount";
import { AccessWatchContext, AuthContext } from "./auth-context";

const AUTH_DISABLED: AuthStatus = {
  auth_required: false,
  authenticated: true,
  sso_login_url: null,
  apply_url: null,
  username: null,
  user_id: null,
  role: null,
  email: null,
  account_expires_at: null,
  permissions: [],
};

const LOGGED_OUT = (previous: AuthStatus | null): AuthStatus => ({
  auth_required: true,
  authenticated: false,
  // the sign-in page still needs to know where single sign-on starts
  sso_login_url: previous?.sso_login_url ?? null,
  apply_url: previous?.apply_url ?? null,
  username: null,
  user_id: null,
  role: null,
  email: null,
  account_expires_at: null,
  permissions: [],
});

/** Backend error code → i18n key for the built-in administrator's local form, so the
 *  gate never invents its own wording. Every other account signs in at the identity
 *  provider, so these two are all `POST /api/auth/login` can answer. */
const LOGIN_ERROR_KEYS: Record<string, string> = {
  "auth.invalid_credentials": "auth.invalidCredentials",
  // failed sign-ins per source address; carries `detail.retry_after` (seconds)
  "auth.rate_limited": "auth.rateLimited",
};

/** Seconds the backend asks the caller to wait (`detail.retry_after`), if any. */
function retryAfterSeconds(detail: unknown): number {
  if (detail && typeof detail === "object" && "retry_after" in detail) {
    const value = Number((detail as { retry_after: unknown }).retry_after);
    if (Number.isFinite(value) && value > 0) return Math.ceil(value);
  }
  return 0;
}

/** Console copy for a local sign-in failure; a wrong name and a wrong password are one code. */
export function loginErrorKey(caught: unknown): { key: string; seconds: number } {
  if (caught instanceof ApiError) {
    const key = LOGIN_ERROR_KEYS[caught.code];
    if (key) return { key, seconds: retryAfterSeconds(caught.detail) };
  }
  return { key: "auth.loginFailed", seconds: 0 };
}

/** The query parameter the backend's OIDC callback redirects back with when a sign-in
 *  through the identity provider did not end in a session (`/?auth_error=<code>`). */
export const SSO_ERROR_PARAM = "auth_error";
/** Not a failure: the identity signed in for the first time (or is still unapproved)
 *  and its account waits for an administrator. Shown as information. */
export const SSO_PENDING_CODE = "auth.account_pending";

const SSO_ERROR_KEYS: Record<string, string> = {
  "auth.account_disabled": "auth.accountDisabled",
  "auth.account_expired": "auth.accountExpired",
  "auth.oidc_unavailable": "auth.sso.unavailable",
  "auth.oidc_no_email": "auth.sso.noEmail",
  "auth.oidc_identity_conflict": "auth.sso.identityConflict",
  "auth.oidc_denied": "auth.sso.denied",
};

/** The refusals that say the identity provider itself cannot be used (it does not answer,
 *  or the console is not set up for it): the page then shows the way in that does not go
 *  through it, the built-in administrator's form. Nobody else is shown that form. */
const PROVIDER_FAULT_CODES = new Set(["auth.oidc_unavailable", "auth.oidc_misconfigured"]);

/** Console copy for a refused provider sign-in. The protocol-level codes (state
 *  mismatch, failed exchange, invalid token, misconfiguration) and anything unknown
 *  share one line: the user can only retry or ask an administrator. */
export function ssoErrorKey(code: string): string {
  return SSO_ERROR_KEYS[code] ?? "auth.sso.failed";
}

/** The sign-in was over when a request of an open page was refused, and the backend had
 *  no reason to name: the cookie ran out, or it was removed by signing out in another tab. */
export const SESSION_OVER_CODE = "auth.session_over";

/** The console's own for "you signed out": the sign-in page after a sign-out says so, and
 *  waits for a click instead of going on to the identity provider by itself. */
export const SIGNED_OUT_CODE = "auth.signed_out";

/** The console's own for "went to the provider by itself too often": see `autoStartAllowed`. */
export const AUTO_STOPPED_CODE = "auth.auto_stopped";

/** Why the person is on the sign-in page although they were signed in: the codes of
 *  `GET /api/auth/status` `session_ended`, and the console's own for "no reason named". */
const ENDED_KEYS: Record<string, string> = {
  "auth.account_disabled": "auth.accountDisabled",
  "auth.account_expired": "auth.accountExpired",
  "auth.account_removed": "auth.ended.removed",
  "auth.session_ended": "auth.ended.signedOut",
  [SESSION_OVER_CODE]: "auth.ended.expired",
  [SIGNED_OUT_CODE]: "auth.ended.self",
  [AUTO_STOPPED_CODE]: "auth.ended.autoStopped",
};

/** Console copy for an ended session; anything unknown reads as the general sentence. */
export function sessionEndedKey(code: string): string {
  return ENDED_KEYS[code] ?? ENDED_KEYS[SESSION_OVER_CODE];
}

/** The shortest time between two reads of the account that nothing forced (navigation,
 *  the window being looked at again). A refused request always reads at once. */
const ACCESS_REFRESH_MIN_MS = 15_000;

function sameAccess(a: AuthStatus, b: AuthStatus): boolean {
  return (
    a.role === b.role &&
    [...(a.permissions ?? [])].sort().join(" ") === [...(b.permissions ?? [])].sort().join(" ")
  );
}

/** The built-in administrator's local form opens by its own address, the sign-in page of
 *  any console address with `?auth=local` (the console then does not go on to the provider).
 *  The operator's manual names `LOCAL_SIGN_IN_URL`, and the page links to it only when a
 *  sign-in came back saying the provider cannot be used; nobody else is shown it. */
const LOCAL_SIGN_IN_PARAM = "auth";
const LOCAL_SIGN_IN_VALUE = "local";
export const LOCAL_SIGN_IN_URL = `/?${LOCAL_SIGN_IN_PARAM}=${LOCAL_SIGN_IN_VALUE}`;

/** Take a parameter the sign-in page read out of the address bar; the rest stays. */
function dropFromAddress(param: string): void {
  const params = new URLSearchParams(window.location.search);
  if (!params.has(param)) return;
  params.delete(param);
  const query = params.toString();
  window.history.replaceState(
    window.history.state,
    "",
    `${window.location.pathname}${query ? `?${query}` : ""}${window.location.hash}`,
  );
}

/** Where the provider sign-in starts for the page the user is on: a plain navigation.
 *  The backend answers 302 to the provider and, after its callback, 302 back to `next`
 *  with the session cookie. `auth_error` and the local form's parameter never travel on. */
export function ssoLoginHref(loginUrl: string, location: Pick<Location, "pathname" | "search">): string {
  const params = new URLSearchParams(location.search);
  params.delete(SSO_ERROR_PARAM);
  params.delete(LOCAL_SIGN_IN_PARAM);
  const query = params.toString();
  const next = `${location.pathname}${query ? `?${query}` : ""}`;
  return `${loginUrl}?next=${encodeURIComponent(next)}`;
}

/** Leaving the console for the identity provider: its end-session page (`assign`), or its
 *  sign-in when the console opens without a session (`replace`: the console's own address
 *  does not stay in the history, so "back" from the provider does not bounce straight back
 *  to it). Properties of an object so a test can replace them (jsdom's `location` methods
 *  cannot be spied on). */
export const browserNavigation = {
  assign: (url: string) => window.location.assign(url),
  replace: (url: string) => window.location.replace(url),
};

/** Set in this tab just before the browser leaves for the provider's end-session page, which
 *  sends it back to the console's first address; taken by the console's first read of the
 *  session there, so that the page that opens says "signed out" and does not go straight on
 *  to the provider's sign-in. Per tab (`sessionStorage`), read once. */
const SIGNED_OUT_MARK = "console.signedOut";

function markSignedOut(): void {
  try {
    window.sessionStorage.setItem(SIGNED_OUT_MARK, "1");
  } catch {
    // no storage in this browser: the provider's sign-in page opens after the sign-out,
    // which asks for the password again (its session was ended)
  }
}

function takeSignedOutMark(): boolean {
  try {
    const marked = window.sessionStorage.getItem(SIGNED_OUT_MARK) === "1";
    window.sessionStorage.removeItem(SIGNED_OUT_MARK);
    return marked;
  } catch {
    return false;
  }
}

/** The brake on going to the provider by itself: a browser (all its tabs: `localStorage`)
 *  that did so `AUTO_STARTS_MOST` times within `AUTO_STARTS_WINDOW_MS` stops on the
 *  console's page and says why, with the button to go on by hand. Restoring a few tabs at
 *  once stays under it; a sign-in that keeps coming back without a session does not. */
const AUTO_STARTS_KEY = "console.autoSignIns";
export const AUTO_STARTS_MOST = 6;
export const AUTO_STARTS_WINDOW_MS = 60_000;

/** Count one automatic start, unless the brake holds. Without storage there is no count. */
export function autoStartAllowed(now = Date.now()): boolean {
  try {
    const stored: unknown = JSON.parse(window.localStorage.getItem(AUTO_STARTS_KEY) ?? "[]");
    const recent = (Array.isArray(stored) ? stored : []).filter(
      (at): at is number => typeof at === "number" && at <= now && now - at < AUTO_STARTS_WINDOW_MS,
    );
    if (recent.length >= AUTO_STARTS_MOST) return false;
    window.localStorage.setItem(AUTO_STARTS_KEY, JSON.stringify([...recent, now]));
    return true;
  } catch {
    return true;
  }
}

/**
 * Whether the console, opened without a session, sends the browser straight on to the
 * identity provider's sign-in, where the login name, the password and "apply for an account"
 * are on one page (the last at the bundled provider, while its registration page is open),
 * instead of showing its own sign-in page first. Only when the console has nothing to say:
 * a provider is configured, no session ended for a reason, no refused sign-in came back
 * (`auth_error`: an outage among them, so a provider that is down is told on this page and
 * never answered with a loop), the built-in administrator's form was not asked for, and the
 * person did not just sign out. Asked of the first read only: a session that ends under an
 * open page shows the page.
 */
export function goesStraightToProvider(
  status: AuthStatus,
  location: Pick<Location, "search">,
  signedOut: boolean,
): boolean {
  if (!status.auth_required || status.authenticated || !status.sso_login_url) return false;
  if (status.session_ended || signedOut) return false;
  const params = new URLSearchParams(location.search);
  return !params.has(SSO_ERROR_PARAM) && params.get(LOCAL_SIGN_IN_PARAM) !== LOCAL_SIGN_IN_VALUE;
}

export function AuthGate({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<AuthStatus | null>(null);
  // why the person is on the sign-in page although they had a session, or that they signed
  // out; null = nothing to say (they are simply not signed in)
  const [ended, setEnded] = useState<string | null>(null);
  const [accessChanged, setAccessChanged] = useState(0);
  // on the way to the identity provider's sign-in: the spinner stays until the page unloads
  const [leaving, setLeaving] = useState(false);
  const lastRead = useRef(0);
  const reading = useRef(false);

  useEffect(() => {
    let active = true;
    api
      .authStatus()
      .then((next) => {
        if (!active) return;
        lastRead.current = Date.now();
        const signedOut = takeSignedOutMark();
        const straight = goesStraightToProvider(next, window.location, signedOut);
        if (straight && next.sso_login_url && autoStartAllowed()) {
          setLeaving(true);
          browserNavigation.replace(ssoLoginHref(next.sso_login_url, window.location));
          return;
        }
        setStatus(next);
        setEnded(
          straight
            ? AUTO_STOPPED_CODE
            : next.auth_required && !next.authenticated
              ? next.session_ended ?? (signedOut ? SIGNED_OUT_CODE : null)
              : null,
        );
      })
      .catch(() => {
        if (active) setStatus(AUTH_DISABLED);
      });
    return () => {
      active = false;
    };
  }, []);

  /** Read the account again under an open page. `kicked`: a request was just refused as
   *  not signed in, so the page is left whatever the read says. */
  const reread = useCallback(async (kicked: boolean) => {
    if (reading.current && !kicked) return;
    reading.current = true;
    try {
      const next = await api.authStatus();
      lastRead.current = Date.now();
      if (next.auth_required && !next.authenticated) {
        setEnded(next.session_ended ?? SESSION_OVER_CODE);
        setStatus(next);
        return;
      }
      if (kicked) {
        // The console's session is good and a request was still refused as not signed in:
        // the data pages' "sign in again" (the provider no longer renews the person's data
        // token), or a sign-in in another tab since. The page is left either way — the
        // workspace list was dropped on the same event, so staying would wait for ever. No
        // reason is shown, the session did not end: one click on the sign-in button and the
        // person is back on this page.
        setEnded(null);
        setStatus(LOGGED_OUT);
        return;
      }
      setStatus((previous) => {
        if (previous === null || !previous.authenticated) return previous;
        if (previous.user_id === next.user_id && !sameAccess(previous, next)) {
          setAccessChanged((n) => n + 1);
        }
        return next;
      });
    } catch {
      if (kicked) {
        setEnded(SESSION_OVER_CODE);
        setStatus(LOGGED_OUT);
      }
    } finally {
      reading.current = false;
    }
  }, []);

  useEffect(() => {
    const onUnauthorized = () => void reread(true);
    const onAccessRefused = () => void reread(false);
    window.addEventListener(AUTH_UNAUTHORIZED_EVENT, onUnauthorized);
    window.addEventListener(AUTH_ACCESS_REFUSED_EVENT, onAccessRefused);
    return () => {
      window.removeEventListener(AUTH_UNAUTHORIZED_EVENT, onUnauthorized);
      window.removeEventListener(AUTH_ACCESS_REFUSED_EVENT, onAccessRefused);
    };
  }, [reread]);

  const refreshAccess = useCallback(
    (now = false) => {
      if (!now && Date.now() - lastRead.current < ACCESS_REFRESH_MIN_MS) return;
      void reread(false);
    },
    [reread],
  );

  const onLogin = useCallback((result: AuthLoginResult) => {
    setEnded(null);
    setStatus((previous) => ({
      auth_required: result.auth_required,
      authenticated: true,
      // the login response does not repeat it; keep what the status said
      sso_login_url: previous?.sso_login_url ?? null,
      apply_url: previous?.apply_url ?? null,
      username: result.username,
      user_id: result.user_id,
      role: result.role,
      email: result.email,
      account_expires_at: result.account_expires_at,
      permissions: result.permissions ?? [],
    }));
  }, []);

  const logout = useCallback(async () => {
    let providerLogout: string | null = null;
    try {
      providerLogout = (await api.logout()).logout_url ?? null;
    } finally {
      // A session that came from the identity provider leaves the provider's own
      // session behind; without visiting its end-session page the next "sign in"
      // would be silent. The provider redirects back to the console afterwards, and the
      // console that opens then says "signed out" rather than going on to the provider.
      if (providerLogout) {
        markSignedOut();
        browserNavigation.assign(providerLogout);
      } else {
        setEnded(SIGNED_OUT_CODE);
        setStatus(LOGGED_OUT);
      }
    }
  }, []);

  const context = useMemo(() => {
    // an open console has no accounts: everybody has full local access
    const isAdmin = !(status?.auth_required ?? false) || status?.role === "admin";
    const granted = new Set(status?.permissions ?? []);
    return {
      authRequired: status?.auth_required ?? false,
      username: status?.username ?? null,
      userId: status?.user_id ?? null,
      role: status?.role ?? null,
      email: status?.email ?? null,
      accountExpiresAt: status?.account_expires_at ?? null,
      isAdmin,
      can: (permission: AgentPermission) => isAdmin || granted.has(permission),
      logout,
    };
  }, [
    logout,
    status?.account_expires_at,
    status?.auth_required,
    status?.email,
    status?.permissions,
    status?.role,
    status?.user_id,
    status?.username,
  ]);

  const watch = useMemo(() => ({ accessChanged, refreshAccess }), [accessChanged, refreshAccess]);

  if (leaving) return <AuthLoading label="auth.leavingForSso" />;
  if (status === null) return <AuthLoading />;
  if (status.auth_required && !status.authenticated) {
    return (
      <LoginPage
        onLogin={onLogin}
        ssoLoginUrl={status.sso_login_url ?? null}
        applyUrl={status.apply_url ?? null}
        ended={ended}
      />
    );
  }
  return (
    <AuthContext.Provider value={context}>
      <AccessWatchContext.Provider value={watch}>{children}</AccessWatchContext.Provider>
    </AuthContext.Provider>
  );
}

function AuthLoading({ label = "auth.checking" }: { label?: string }) {
  const { t } = useTranslation();
  return <V2AuthLoading label={t(label)} reason="auth" />;
}

/** The console's create → deploy → invoke → observe loop, beside the form. */
const HERO_STEPS = [
  { key: "create", icon: "generate" },
  { key: "deploy", icon: "deploy" },
  { key: "invoke", icon: "chat" },
  { key: "observe", icon: "observe" },
] as const;

function LoginPage({
  onLogin,
  ssoLoginUrl,
  applyUrl,
  ended,
}: {
  onLogin: (result: AuthLoginResult) => void;
  /** null = no identity provider is configured: only the built-in administrator signs in */
  ssoLoginUrl: string | null;
  /** null = accounts are not applied for through this console */
  applyUrl: string | null;
  /** why a session the person had is over (`sessionEndedKey`); null = nothing to say */
  ended: string | null;
}) {
  const { t } = useTranslation();
  // With a provider the page offers ONE button. The built-in administrator's local form
  // (the way in while the provider is down) opens by `LOCAL_SIGN_IN_URL`, linked from the
  // page only after a sign-in that found the provider unusable; the parameter stays in the
  // address while the form shows, so a reload keeps it.
  const [localForm, setLocalForm] = useState(
    () => new URLSearchParams(window.location.search).get(LOCAL_SIGN_IN_PARAM) === LOCAL_SIGN_IN_VALUE,
  );
  // Read once, then taken out of the address bar so a reload does not show it again.
  const [ssoError] = useState(() =>
    new URLSearchParams(window.location.search).get(SSO_ERROR_PARAM),
  );
  useEffect(() => dropFromAddress(SSO_ERROR_PARAM), []);
  const leaveLocalForm = () => {
    dropFromAddress(LOCAL_SIGN_IN_PARAM);
    setLocalForm(false);
  };

  return (
    <V2AuthFrame testId="auth-page">
      <div className="v2-auth-split">
        <section className="v2-auth-hero">
          <h1>{t("auth.v2.heroTitle")}</h1>
          <p>{t("auth.v2.heroBody")}</p>
          <ol className="v2-auth-steps">
            {HERO_STEPS.map(({ key, icon }) => (
              <li key={key}>
                <span className="ico"><Icon name={icon} size={18} /></span>
                <div>
                  <b>{t(`auth.v2.steps.${key}.title`)}</b>
                  <span>{t(`auth.v2.steps.${key}.body`)}</span>
                </div>
              </li>
            ))}
          </ol>
        </section>
        <div className="v2-card v2-auth-card">
          <div className="v2-card-body">
            {/* a sign-in that just came back with its own answer speaks for itself */}
            {ended && !ssoError ? (
              <div className="v2-auth-ended" role="status" data-testid="auth-ended">
                <Icon name="info" size={16} />
                <span>{t(sessionEndedKey(ended))}</span>
              </div>
            ) : null}
            {ssoLoginUrl && !localForm ? (
              <SsoSignIn loginUrl={ssoLoginUrl} applyUrl={applyUrl} errorCode={ssoError} />
            ) : (
              <SignInForm
                onLogin={(result) => {
                  // the console that opens now must not carry the form's parameter on
                  dropFromAddress(LOCAL_SIGN_IN_PARAM);
                  onLogin(result);
                }}
                onBack={ssoLoginUrl ? leaveLocalForm : undefined}
              />
            )}
          </div>
        </div>
      </div>
    </V2AuthFrame>
  );
}

function Field({ id, label, children }: {
  id: string;
  label: string;
  children: ReactNode;
}) {
  return (
    <div className="v2-field">
      <label htmlFor={id}>{label}</label>
      {children}
    </div>
  );
}

/** Sign-in through the identity provider: one button, a plain navigation. */
function SsoSignIn({
  loginUrl,
  applyUrl,
  errorCode,
}: {
  loginUrl: string;
  applyUrl: string | null;
  /** `?auth_error=` of the provider sign-in that just came back, if any */
  errorCode: string | null;
}) {
  const { t } = useTranslation();
  const pending = errorCode === SSO_PENDING_CODE;
  return (
    <div data-testid="auth-sso">
      {pending ? (
        <div data-testid="auth-sso-pending">
          <div className="v2-auth-icon wait" aria-hidden="true">
            <Icon name="pending" size={22} />
          </div>
          <h2>{t("auth.sso.pendingTitle")}</h2>
          <p className="sub">{t("auth.sso.pendingBody")}</p>
        </div>
      ) : (
        <>
          <h2>{t("auth.title")}</h2>
          {/* "approved after a first sign-in" is how an account begins only where nobody
              applies for one; where they do, the line under "apply" says how */}
          <p className="sub">{t(applyUrl ? "auth.sso.subtitleApply" : "auth.sso.subtitle")}</p>
        </>
      )}
      <div className="v2-auth-error" role="alert" aria-live="polite" data-testid="auth-sso-error">
        {errorCode && !pending ? t(ssoErrorKey(errorCode)) : ""}
      </div>
      <a
        className="v2-btn primary v2-auth-submit"
        href={ssoLoginHref(loginUrl, window.location)}
        data-testid="auth-sso-button"
      >
        <Icon name="key" size={16} />
        {t("auth.sso.signIn")}
      </a>
      {applyUrl ? <ApplyForAccount applyUrl={applyUrl} /> : null}
      {errorCode && PROVIDER_FAULT_CODES.has(errorCode) ? (
        <p className="v2-auth-alt" data-testid="auth-local-way">
          <span>{t("auth.local.whileDown")}</span>{" "}
          <a className="v2-link" href={LOCAL_SIGN_IN_URL} data-testid="auth-local-link">
            {t("auth.local.title")}
          </a>
        </p>
      ) : null}
    </div>
  );
}

/** The built-in administrator's local sign-in — the only password this console checks. */
function SignInForm({
  onLogin,
  onBack,
}: {
  onLogin: (result: AuthLoginResult) => void;
  /** back to the single sign-on button; absent when no provider is configured. With a
   *  provider this form is the break-glass sign-in, and says so. */
  onBack?: () => void;
}) {
  const { t } = useTranslation();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!username.trim() || !password) {
      setError(t("auth.missingCredentials"));
      return;
    }

    setError("");
    setSubmitting(true);
    try {
      const result = await api.login(username.trim(), password);
      onLogin(result);
    } catch (caught) {
      const { key, seconds } = loginErrorKey(caught);
      setError(t(key, { seconds }));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <form onSubmit={submit} noValidate data-testid="auth-local-form">
      <h2>{t(onBack ? "auth.local.title" : "auth.title")}</h2>
      <p className="sub">{t(onBack ? "auth.local.subtitle" : "auth.v2.subtitle")}</p>

      <div className="v2-auth-fields">
        <Field id="auth-username" label={t("auth.v2.username")}>
          <input
            id="auth-username"
            className="v2-input"
            autoComplete="username"
            value={username}
            onChange={(event) => setUsername(event.target.value)}
            disabled={submitting}
            autoFocus
          />
        </Field>
        <Field id="auth-password" label={t("auth.v2.password")}>
          <input
            id="auth-password"
            className="v2-input"
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            disabled={submitting}
          />
        </Field>
      </div>

      <div className="v2-auth-error" role="alert" aria-live="polite">
        {error}
      </div>
      <button className="v2-btn primary v2-auth-submit" type="submit" disabled={submitting}>
        {submitting ? (
          <Icon name="loading" className="spin" size={16} />
        ) : (
          <Icon name="sign-in" size={16} />
        )}
        {submitting ? t("auth.v2.signingIn") : t("auth.v2.signIn")}
      </button>
      {onBack ? (
        <p className="v2-auth-alt">
          <button type="button" className="v2-link" onClick={onBack} data-testid="auth-sso-back">
            {t("auth.sso.backToSso")}
          </button>
        </p>
      ) : null}
    </form>
  );
}
