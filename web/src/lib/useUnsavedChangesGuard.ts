import { useCallback, useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";

/** `pendingHref` sentinel for a Back/Forward leave request, which has no URL of its own
 * (unlike an in-app link click) -- confirming it means `history.back()`, not `navigate()`. */
const BACK_SENTINEL = "\0back";

/** Marks a history entry the guard pushed itself, so re-arming across a dirty -> saved ->
 * dirty-again cycle on the same mount (without the entry ever being consumed by a
 * confirmed Back) does not push a second, redundant duplicate on top of the first. */
const GUARD_MARK = "__cryoUnsavedGuard";

/**
 * Warns before edits are lost while `dirty`: the browser prompt on reload/close, an
 * in-app confirm for clicks on internal links, and the same confirm for the browser's
 * Back/Forward buttons and swipe-back gesture. The app uses <BrowserRouter>, which has no
 * useBlocker (that needs a data router), so Back/Forward is caught with a `popstate`
 * listener instead: by the time `popstate` fires the browser has already moved off the
 * guarded entry, so a popstate handler can't "cancel" the navigation the way `click` or
 * `beforeunload` can.
 *
 * Instead, while dirty, the guard pushes one duplicate history entry on top of the real
 * current one (same URL, so nothing visibly changes). Back consumes that duplicate and
 * lands the user back on the real current entry -- still the same page, still dirty --
 * which is exactly where "ask before leaving" should show the confirm dialog rather than
 * already having left. Confirming calls `history.back()` once more, which is now the
 * navigation the user actually asked for; cancelling re-pushes the duplicate so a second
 * Back press is caught the same way.
 *
 * The duplicate is deliberately left in place rather than popped on cleanup (save,
 * unmount, or any other way `dirty` stops being true without the user leaving through
 * this guard): other in-app navigation -- notably PresetDetail's own tab switcher, which
 * uses `setSearchParams(..., { replace: true })` on the same entry -- can run in the same
 * commit, and a `history.back()` racing that would pop the entry the app just navigated
 * to rather than the guard's stale duplicate. The cost is one extra, visually identical
 * Back press before the real previous page is reached if the user never triggers this
 * guard's own dialog in a given dirty period; that is a minor, known trade-off, not a
 * correctness issue. `history.state` carries a marker so a dirty -> saved -> dirty-again
 * cycle on the same mount reuses that one duplicate instead of stacking a new one each time.
 */
export const useUnsavedChangesGuard = (dirty: boolean) => {
  const navigate = useNavigate();
  const [pendingHref, setPendingHref] = useState<string | null>(null);
  // True for exactly the one popstate confirmLeave's own history.back() causes; every
  // other popstate while dirty is a real Back/Forward press to intercept.
  const ownPopRef = useRef(false);

  useEffect(() => {
    if (!dirty) return;
    const onBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    const onClick = (event: MouseEvent) => {
      if (event.defaultPrevented || event.button !== 0) return;
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      const anchor = (event.target as Element | null)?.closest?.("a[href]");
      if (!(anchor instanceof HTMLAnchorElement)) return;
      if (anchor.target && anchor.target !== "_self") return;
      if (anchor.hasAttribute("download")) return;
      const url = new URL(anchor.href, window.location.href);
      if (url.origin !== window.location.origin) return;
      if (url.pathname === window.location.pathname && url.search === window.location.search) return;
      event.preventDefault();
      event.stopPropagation();
      setPendingHref(`${url.pathname}${url.search}${url.hash}`);
    };
    const alreadyArmed = (window.history.state as Record<string, unknown> | null)?.[GUARD_MARK] === true;
    if (!alreadyArmed) {
      window.history.pushState({ [GUARD_MARK]: true }, "", window.location.href);
    }
    const onPopState = () => {
      if (ownPopRef.current) {
        ownPopRef.current = false;
        return;
      }
      window.history.pushState({ [GUARD_MARK]: true }, "", window.location.href);
      setPendingHref(BACK_SENTINEL);
    };
    window.addEventListener("beforeunload", onBeforeUnload);
    document.addEventListener("click", onClick, true);
    window.addEventListener("popstate", onPopState);
    return () => {
      window.removeEventListener("beforeunload", onBeforeUnload);
      document.removeEventListener("click", onClick, true);
      window.removeEventListener("popstate", onPopState);
    };
  }, [dirty]);

  const confirmLeave = useCallback(() => {
    const href = pendingHref;
    setPendingHref(null);
    if (href === BACK_SENTINEL) {
      ownPopRef.current = true;
      window.history.back();
    } else if (href) {
      navigate(href);
    }
  }, [navigate, pendingHref]);

  const cancelLeave = useCallback(() => setPendingHref(null), []);

  return { pendingHref, confirmLeave, cancelLeave };
};
