<#--
  The product's introduction beside the sign-in card, as the console's own sign-in page shows it
  (launchpad/frontend/src/auth/AuthGate.tsx, HERO_STEPS). Included by login.ftl only: the other pages
  of the provider show the card alone.

  The words are realm localization the initializer writes (idp/init/registration.py, SIGN_IN_PAGE),
  the same words as the console's (idp/tests/test_login_theme.py holds the two together); every one
  is printed with ${msg(...)}, which escapes it like Keycloak's own texts. Nothing a request brings
  is printed here. Until the realm has the words (an image that is newer than the realm), msg()
  answers the key itself, and the introduction is left out.

  The four drawings are the console's: Cloudscape's gen-ai glyph (Apache License 2.0) and lucide's
  rocket, messages-square and activity (ISC License, LICENSE-icons.txt), with the console's line width.
-->
<#if msg("lpHeroTitle") != "lpHeroTitle">
<section id="lp-hero" class="lp-hero" aria-labelledby="lp-hero-title">
  <h2 id="lp-hero-title">${msg("lpHeroTitle")}</h2>
  <p>${msg("lpHeroBody")}</p>
  <ol class="lp-hero-steps">
    <li>
      <span class="lp-hero-ico" aria-hidden="true"><svg width="18" height="18" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7777777777777777" focusable="false"><path d="M6.15 10.365 8 15.005l1.86-4.64 4.64-1.86-4.64-1.85L8 2.005l-1.85 4.65-4.65 1.85 4.65 1.86Z" stroke-linejoin="round"/><path d="M2.38 4.915c.02.05.07.08.12.08.05 0 .12-.08.12-.08l.66-1.64 1.64-.66a.13.13 0 0 0 .08-.12c0-.05-.08-.12-.08-.12l-1.64-.66-.66-1.64c-.04-.1-.2-.1-.24 0l-.66 1.64-1.64.66a.13.13 0 0 0-.08.12c0 .05.08.12.08.12l1.64.66.66 1.64Z" fill="currentColor" stroke="none"/></svg></span>
      <div><b>${msg("lpStepCreateTitle")}</b><span>${msg("lpStepCreateBody")}</span></div>
    </li>
    <li>
      <span class="lp-hero-ico" aria-hidden="true"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6666666666666665" stroke-linecap="round" stroke-linejoin="round" focusable="false"><path d="M12 15v5s3.03-.55 4-2c1.08-1.62 0-5 0-5"/><path d="M4.5 16.5c-1.5 1.26-2 5-2 5s3.74-.5 5-2c.71-.84.7-2.13-.09-2.91a2.18 2.18 0 0 0-2.91-.09"/><path d="M9 12a22 22 0 0 1 2-3.95A12.88 12.88 0 0 1 22 2c0 2.72-.78 7.5-6 11a22.4 22.4 0 0 1-4 2z"/><path d="M9 12H4s.55-3.03 2-4c1.62-1.08 5 .05 5 .05"/></svg></span>
      <div><b>${msg("lpStepDeployTitle")}</b><span>${msg("lpStepDeployBody")}</span></div>
    </li>
    <li>
      <span class="lp-hero-ico" aria-hidden="true"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6666666666666665" stroke-linecap="round" stroke-linejoin="round" focusable="false"><path d="M16 10a2 2 0 0 1-2 2H6.828a2 2 0 0 0-1.414.586l-2.202 2.202A.71.71 0 0 1 2 14.286V4a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/><path d="M20 9a2 2 0 0 1 2 2v10.286a.71.71 0 0 1-1.212.502l-2.202-2.202A2 2 0 0 0 17.172 19H10a2 2 0 0 1-2-2v-1"/></svg></span>
      <div><b>${msg("lpStepInvokeTitle")}</b><span>${msg("lpStepInvokeBody")}</span></div>
    </li>
    <li>
      <span class="lp-hero-ico" aria-hidden="true"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6666666666666665" stroke-linecap="round" stroke-linejoin="round" focusable="false"><path d="M22 12h-2.48a2 2 0 0 0-1.93 1.46l-2.35 8.36a.25.25 0 0 1-.48 0L9.24 2.18a.25.25 0 0 0-.48 0l-2.35 8.36A2 2 0 0 1 4.49 12H2"/></svg></span>
      <div><b>${msg("lpStepObserveTitle")}</b><span>${msg("lpStepObserveBody")}</span></div>
    </li>
  </ol>
</section>
</#if>
