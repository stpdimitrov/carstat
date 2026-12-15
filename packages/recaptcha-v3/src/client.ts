// Browser side: load Google's script once, then get a fresh token per action.

interface Grecaptcha {
  ready(cb: () => void): void;
  execute(siteKey: string, options: { action: string }): Promise<string>;
}

declare global {
  interface Window {
    grecaptcha?: Grecaptcha;
  }
}

let loading: Promise<Grecaptcha> | undefined;

function load(siteKey: string, nonce?: string): Promise<Grecaptcha> {
  loading ??= new Promise<Grecaptcha>((resolve, reject) => {
    const script = document.createElement("script");
    script.src = `https://www.google.com/recaptcha/api.js?render=${encodeURIComponent(siteKey)}`;
    script.async = true;
    if (nonce) script.nonce = nonce;
    script.onload = () => window.grecaptcha!.ready(() => resolve(window.grecaptcha!));
    script.onerror = () => {
      loading = undefined; // allow a retry
      reject(new Error("Failed to load the reCAPTCHA script"));
    };
    document.head.appendChild(script);
  });
  return loading;
}

/**
 * Get a token for `action` (letters, digits, / and _ only).
 * Call it right before submitting: tokens expire after 2 minutes and verify only once.
 */
export async function getRecaptchaToken(siteKey: string, action: string, nonce?: string): Promise<string> {
  if (!/^[A-Za-z0-9/_]+$/.test(action)) throw new Error(`Invalid reCAPTCHA action "${action}"`);
  const g = await load(siteKey, nonce);
  return g.execute(siteKey, { action });
}
