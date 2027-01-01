// Thinny · Hermes Webapp v1.1.2. Presentation only, not access control.
const css = `
  :root[data-shell="portal"] {
    /* Market has no nav spot. The capabilities spot is Connections. */
    & [data-slot="rail-core"] .portal-nav-row:is([data-nav-spot="profiles"], [aria-label="Hermes Market"], [data-nav-spot="artifacts"], [data-nav-spot="cron"]),
    & [data-slot="agent-section"] > .portal-section-header > span.portal-section-title,
    & [data-slot="gateway-heading"] .portal-device-add,
    & .portal-agent-menu [role="menuitem"]:has(.portal-agent-menu-icon, .codicon-edit),

    /* Model and effort; leave voice checkboxes, attachments and approvals alone. */
    & [data-slot="portal-composer-model-slot"],
    & [role="menu"]:has(> .portal-composer-voice-row, > [role="menuitem"]:first-child > .codicon-chip):has(> [role="menuitemcheckbox"]) > :is([role="menuitem"], [role="separator"]),

    /* Keep Settings, Appearance and the interface-mode switch at every width. */
    & [data-slot="device-menu"] .portal-device-group:has([data-pixel-icon="chart-line"]),
    & [data-slot="settings-home-agent-settings-link"],
    & [data-slot="settings-home-banner-agent-settings"],
    /* Models & fallbacks, Providers & Keys, Advanced have no per-row id. */
    & .settings-home-row:has(> [data-pixel-icon="cpu"], > [data-pixel-icon="zap"], > [data-pixel-icon="settings-cog"]) {
      display: none !important;
    }
  }
`

const modeKey = 'hermes.desktop.interfaceMode.v1'
const collapsedKey = 'hermes.desktop.globalNavCollapsed.v1'
const widthKey = 'hermes.desktop.globalNavWidth.v1'

// Only borrow the native snap when neither rail preference exists. Hermes writes the
// boolean synchronously. Remove just that temporary write; never undo a user resize.
function toggleUnsetRail(badge, collapse) {
  if (!badge?.isConnected || badge.closest('[data-dragging]') || badge.getAttribute('aria-expanded') !== String(collapse)) return false
  try {
    if (localStorage.getItem(collapsedKey) !== null || localStorage.getItem(widthKey) !== null) return false
    badge.click()
    if (localStorage.getItem(collapsedKey) === String(collapse)) localStorage.removeItem(collapsedKey)
    return true
  } catch {
    return false
  }
}

export default {
  id: 'thinny-minimal',
  name: 'Thinny Minimal',
  register(ctx) {
    if (window.__HERMES_UI_SURFACE__ !== 'webapp') return

    const root = document.documentElement
    const style = document.createElement('style')
    style.id = this.id
    style.textContent = css
    let borrowed = false
    let badge = null

    // v1.1.2 has no SDK mode subscription. Its Advanced status bar is a direct
    // body child even when folded, including during a temporary Advanced preview.
    function sync() {
      const railMounted = root.dataset.shell === 'portal' && root.hasAttribute('data-global-nav-collapsed')
      let simple = false
      try {
        simple = railMounted && localStorage.getItem(modeKey) === 'simple' &&
          !document.querySelector('body > [data-slot="portal-status-bar"]')
      } catch { /* Missing/inaccessible preferences: stock UI. */ }

      // Compact replaces the button with a span. Defer a pending snap or restore
      // until the button returns, without watching pointer movement or enforcing a width.
      const header = railMounted ? document.querySelector('[data-slot="global-nav-header"]') : null
      if (header) observer.observe(header, { childList: true })
      const button = header && header.querySelector('button[data-slot="global-nav-badge"]')
      if (simple === style.isConnected && button === badge) return
      badge = button
      if (simple) {
        if (!style.isConnected) document.head.append(style)
        if (!borrowed) borrowed = toggleUnsetRail(badge, true)
      } else {
        style.remove()
        if (borrowed && badge) {
          toggleUnsetRail(badge, false)
          borrowed = false
        }
      }
    }

    const observer = new MutationObserver(sync)
    observer.observe(root, { attributes: true, attributeFilter: ['data-shell', 'data-global-nav-collapsed'] })
    observer.observe(document.body, { childList: true })
    ctx.onDispose(() => {
      observer.disconnect()
      style.remove()
      if (borrowed) toggleUnsetRail(badge, false)
    })
    sync()
  }
}
