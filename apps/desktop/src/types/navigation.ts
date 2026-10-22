// Top-level views reachable from the persistent sidebar, plus 'batchDetails'
// (Phase 9E) — reached only by opening a batch from Home, not from the
// sidebar itself, so it deliberately has no sidebar nav item of its own.
//
// 'editing' (Phase 10D) replaces the old dedicated 'watch' view — Watch,
// Ring, Bracelet, and (Phase 12C) Earring now all enter through the same
// shared Editing setup screen, distinguished by an `editingProduct` piece of
// state (see App.tsx) rather than by separate views. This is a
// navigation-shell change only; Watch's own annotation/validation/session
// behavior is unaffected.
//
// 'preprocessingWorkspace' (Phase 10F correction) — the dedicated live-run
// screen, separate from 'preprocessing' (the listing/launcher: Configure +
// recent batches). 'preprocessing' never shows a running job inline anymore;
// opening or starting one navigates to this view instead, whose own Back
// returns to 'preprocessing', not 'home'.
// 'sandboxDashboard'/'sandboxConfiguration' (Phase 15.2) — Sandbox's own
// top-level workflow, architecturally isolated from every Legacy view
// above. Sandbox's actual state (selected Temporary Batch, in-progress
// Universal Configuration) lives in its own SandboxWorkflowContext
// (src/sandbox/context/), never here — these two values exist only so the
// one shared App.tsx router can reach Sandbox's screens at all.
// 'sandboxFinalReview' (Phase 15.6) — reached only from SandboxRunPanel's
// "Review Results" action once a run has a reviewable terminal status,
// mirroring 'batchDetails''s own "no sidebar item of its own" pattern.
export type AppView =
  | 'home'
  | 'preprocessing'
  | 'preprocessingWorkspace'
  | 'editing'
  | 'settings'
  | 'batchDetails'
  | 'sandboxDashboard'
  | 'sandboxConfiguration'
  | 'sandboxFinalReview'

// Which product the shared Editing setup screen is currently configuring.
// Sidebar shortcuts (Watches/Rings/Bracelets/Earrings) each preselect one;
// Home's generic "Editing" entry leaves it at the screen's own default.
export type EditingProduct = 'watch' | 'ring' | 'bracelet' | 'earring' | 'gemstone'

// Where Preprocessing's "Continue to Editing" hand-off can send images. Gemstone
// is an Editing product choice but has no Legacy Editing pipeline to hand off
// to, so it is deliberately not a destination.
export type HandoffDestination = Exclude<EditingProduct, 'gemstone'>
