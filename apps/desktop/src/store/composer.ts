import { atom } from 'nanostores'

import { deriveDraftTitle } from '@/lib/draft-title'
import { triggerHaptic } from '@/lib/haptics'
import { readJson, writeJson } from '@/lib/storage'

export interface ComposerAttachment {
  id: string
  /** Renderer-lifetime identity for one attachment occurrence. Unlike `id`,
   * which is content/path-derived, this survives draft cloning but changes
   * when the user removes and re-adds the same attachment. */
  occurrenceId?: string
  kind: 'file' | 'folder' | 'image' | 'terminal' | 'url'
  label: string
  detail?: string
  refText?: string
  /** Legacy/on-demand full source. New local image chips omit this and read
   * `path` only when the lightbox opens, avoiding retained multi-MB base64. */
  previewUrl?: string
  /** Downscaled data URL for the attachment card and optimistic bubble only. */
  thumbnailUrl?: string
  path?: string
  /** Bounded source text from a Hermes-generated large paste, sent only to the title path. */
  titlePreview?: string
  attachedSessionId?: string
  /** Set while the file/image bytes are being staged into the session
   * workspace (remote upload or local stage), and 'error' if that failed.
   * Drives the spinner / error state on the composer attachment card. */
  uploadState?: 'uploading' | 'error'
}

export type ComposerAttachmentPatch = Partial<Omit<ComposerAttachment, 'id' | 'occurrenceId'>>

export const $composerDraft = atom('')
export const $composerAttachments = atom<ComposerAttachment[]>([])
export const $composerTerminalSelections = atom<Record<string, string>>({})

// Latched because opening a fresh session may remount the main composer before
// it can start voice. Session-tile composers deliberately never consume this.
export const $voiceConversationStartRequest = atom(0)
let nextVoiceStartRequest = 0
let handledVoiceStartRequest = 0
export const createComposerAttachmentOccurrenceId = (): string => crypto.randomUUID()

export const requestVoiceConversationStart = (): void => $voiceConversationStartRequest.set(++nextVoiceStartRequest)

export const takeVoiceConversationStart = (current: number): boolean => {
  if (current <= handledVoiceStartRequest) {
    return false
  }

  handledVoiceStartRequest = current

  return true
}

// ---------------------------------------------------------------------------
// Composer scopes — one live attachment set PER MOUNTED COMPOSER. The main
// chat's scope wraps the module-level atom above (all existing readers keep
// working); each session tile creates its own so two composers on screen
// never share chips. Draft text needs no scope: it lives in each ChatBar's
// DOM + draftRef and stashes per session key already.
// ---------------------------------------------------------------------------

export interface ComposerAttachmentScope {
  $attachments: ReturnType<typeof atom<ComposerAttachment[]>>
  add(attachment: ComposerAttachment): void
  clear(): void
  remove(id: string): ComposerAttachment | null
  removeOccurrences(attachments: readonly ComposerAttachment[]): void
  setUploadState(id: string, uploadState?: ComposerAttachment['uploadState']): void
  update(attachment: ComposerAttachment): boolean
  updateIfCurrent(expected: ComposerAttachment, patch: ComposerAttachmentPatch): boolean
}

function attachmentOccurrenceIndex(attachments: ComposerAttachment[], expected: ComposerAttachment): number {
  return attachments.findIndex(item =>
    expected.occurrenceId === undefined
      ? item === expected
      : item.id === expected.id && item.occurrenceId === expected.occurrenceId
  )
}

export function createComposerAttachmentScope($attachments = atom<ComposerAttachment[]>([])): ComposerAttachmentScope {
  return {
    $attachments,
    add(attachment) {
      const previous = $attachments.get()
      const next = upsertAttachment(previous, attachment)
      $attachments.set(next)

      if (next.length > previous.length && attachment.kind !== 'url') {
        triggerHaptic('selection')
      }
    },
    clear() {
      $attachments.set([])
    },
    remove(id) {
      const current = $attachments.get()
      const removed = current.find(attachment => attachment.id === id) || null
      $attachments.set(current.filter(attachment => attachment.id !== id))

      return removed
    },
    removeOccurrences(attachments) {
      const current = $attachments.get()

      const submittedOccurrences = new Set(
        attachments
          .filter(attachment => attachment.occurrenceId !== undefined)
          .map(attachment => `${attachment.id}\u0000${attachment.occurrenceId}`)
      )

      const submittedLegacy = new Set(attachments.filter(attachment => attachment.occurrenceId === undefined))

      const next = current.filter(attachment =>
        attachment.occurrenceId === undefined
          ? !submittedLegacy.has(attachment)
          : !submittedOccurrences.has(`${attachment.id}\u0000${attachment.occurrenceId}`)
      )

      // Preserve clear()'s notification semantics even when no captured
      // occurrence remains. Some composer consumers settle local state on the
      // successful-submit store emission.
      $attachments.set(next)
    },
    setUploadState(id, uploadState) {
      const current = $attachments.get()
      const index = current.findIndex(attachment => attachment.id === id)

      if (index < 0) {
        return
      }

      const next = [...current]
      next[index] = { ...next[index]!, uploadState }
      $attachments.set(next)
    },
    update(attachment) {
      const current = $attachments.get()
      const index = current.findIndex(item => item.id === attachment.id)

      if (index < 0) {
        return false
      }

      const next = [...current]
      next[index] = attachment
      $attachments.set(next)

      return true
    },
    updateIfCurrent(expected, patch) {
      const current = $attachments.get()
      const index = attachmentOccurrenceIndex(current, expected)

      if (index < 0) {
        return false
      }

      const next = [...current]
      next[index] = { ...next[index]!, ...patch }
      $attachments.set(next)

      return true
    }
  }
}

/** The main chat's scope — the module-level atom, so every existing
 *  `$composerAttachments` reader/writer IS this scope. */
export const mainComposerScope = createComposerAttachmentScope($composerAttachments)

// Per-thread draft stash for the decoupled composer. Session lifecycle never
// touches this — only ChatBar's scope swap reads/writes it. Text mirrors to
// localStorage; staged attachment chips mirror to their own key below, never
// with their blobs or upload state.
export const SESSION_DRAFTS_STORAGE_KEY = 'hermes:composer-drafts:v3'

const NEW_SESSION_DRAFT_KEY = '__new__'
const MAX_PERSISTED_DRAFTS = 50
/** Staged attachment chips for the persisted drafts. A SEPARATE key from the
 *  text above, which is a Record<string, string> other code already depends on.
 *  Scoped per STORED SESSION, exactly like the text key — never per profile, so
 *  no profile-rename migration applies (apps/desktop/AGENTS.md). */
export const SESSION_DRAFT_ATTACHMENTS_STORAGE_KEY = 'hermes:composer-draft-attachments:v1'
const MAX_PERSISTED_ATTACHMENTS_PER_DRAFT = 12
const MAX_PERSISTED_ATTACHMENT_LABEL = 400
/** Kinds whose content is recoverable after a relaunch. 'terminal' is excluded:
 *  its text lives in $composerTerminalSelections, a memory-only atom, so a
 *  restored terminal chip would silently send no terminal context. */
const PERSISTABLE_ATTACHMENT_KINDS = new Set<ComposerAttachment['kind']>(['file', 'folder', 'image', 'url'])
const EMPTY_SESSION_DRAFT: SessionDraft = { attachments: [], text: '' }

export interface SessionDraft {
  attachments: ComposerAttachment[]
  text: string
}

const draftKey = (scope: string | null | undefined) => scope?.trim() || NEW_SESSION_DRAFT_KEY

/** Inline "Restored your unsent message" notice for the fresh draft (see
 *  `adoptGoneSessionDraft`). `null` = nothing to show. */
export interface RestoredDraftNotice {
  /** The dead stored-session key the text came from. */
  fromKey: string
  /** The text as restored — Undo only applies while the draft still equals it. */
  text: string
}

export const $restoredDraftNotice = atom<RestoredDraftNotice | null>(null)

const cloneDraft = (draft: SessionDraft): SessionDraft => ({
  attachments: draft.attachments.map(attachment => ({ ...attachment })),
  text: draft.text
})

/** What survives a relaunch: the durable locator and the label, never the heavy
 *  blobs and never the staging state. previewUrl/thumbnailUrl are multi-MB data
 *  URLs that would blow the quota and take the TEXT down with them.
 *  attachedSessionId and uploadState are deliberately dropped: a stale
 *  attachedSessionId would make submit skip re-upload and point at a staging ref
 *  from a dead backend process, and a stale uploadState:'uploading' would paint a
 *  permanent spinner AND permanently suppress re-staging (the eager-upload gate in
 *  app/session/hooks/use-prompt-actions/index.ts requires both to be absent).
 *  Stripped, a restored chip re-stages from `path` on the next real submit. */
export function persistableDraftAttachment(attachment: ComposerAttachment): ComposerAttachment | null {
  if (!PERSISTABLE_ATTACHMENT_KINDS.has(attachment.kind)) {
    return null
  }

  const locator = attachment.path?.trim() || attachment.refText?.trim()

  if (!attachment.id || !locator) {
    return null
  }

  return {
    id: attachment.id,
    kind: attachment.kind,
    label: attachment.label.slice(0, MAX_PERSISTED_ATTACHMENT_LABEL),
    ...(attachment.detail ? { detail: attachment.detail.slice(0, MAX_PERSISTED_ATTACHMENT_LABEL) } : {}),
    ...(attachment.refText ? { refText: attachment.refText } : {}),
    ...(attachment.path ? { path: attachment.path } : {})
  }
}

/** Validates one persisted record. Anything unexpected yields [] for that key:
 *  a hand-edited or truncated value must never throw into module init. */
export function parsePersistedDraftAttachments(value: unknown): ComposerAttachment[] {
  if (!Array.isArray(value)) {
    return []
  }

  return value
    .flatMap(item => {
      if (!item || typeof item !== 'object' || Array.isArray(item)) {
        return []
      }

      const raw = item as Partial<ComposerAttachment>

      if (typeof raw.id !== 'string' || typeof raw.label !== 'string' || typeof raw.kind !== 'string') {
        return []
      }

      const kept = persistableDraftAttachment({
        id: raw.id,
        kind: raw.kind as ComposerAttachment['kind'],
        label: raw.label,
        ...(typeof raw.detail === 'string' ? { detail: raw.detail } : {}),
        ...(typeof raw.refText === 'string' ? { refText: raw.refText } : {}),
        ...(typeof raw.path === 'string' ? { path: raw.path } : {})
      })

      return kept ? [kept] : []
    })
    .slice(0, MAX_PERSISTED_ATTACHMENTS_PER_DRAFT)
}

function loadPersistedDraftTexts(): [string, SessionDraft][] {
  const attachmentsByKey = readJson<Record<string, unknown>>(SESSION_DRAFT_ATTACHMENTS_STORAGE_KEY)

  const chipsByKey =
    attachmentsByKey && typeof attachmentsByKey === 'object' && !Array.isArray(attachmentsByKey)
      ? attachmentsByKey
      : null

  const stagedFor = (key: string): ComposerAttachment[] =>
    chipsByKey ? parsePersistedDraftAttachments(chipsByKey[key]) : []

  try {
    const raw = window.localStorage.getItem(SESSION_DRAFTS_STORAGE_KEY)
    const texts = raw ? (JSON.parse(raw) as Record<string, string>) : {}
    // An attachment-only draft may have no text entry: its chips alone bring it
    // back (B3). Text keys first, in their saved MRU order.
    const keys = new Set([...Object.keys(texts), ...(chipsByKey ? Object.keys(chipsByKey) : [])])

    return [...keys].flatMap(key => {
      const attachments = stagedFor(key)
      const text = typeof texts[key] === 'string' ? texts[key] : ''

      return text || attachments.length > 0 ? [[key, { attachments, text }] as [string, SessionDraft]] : []
    })
  } catch {
    return []
  }
}

const draftsBySession = new Map<string, SessionDraft>(loadPersistedDraftTexts())

/**
 * Patch one asynchronous attachment occurrence wherever the main composer owns
 * it. During a session switch the occurrence moves from the live atom into the
 * per-session in-memory draft stash; a preview may finish on either side of
 * that handoff. Updating both stores is safe because occurrence ids are unique,
 * and merging into the latest object preserves concurrent staging metadata.
 */
export function patchMainComposerAttachmentOccurrence(
  expected: ComposerAttachment,
  patch: ComposerAttachmentPatch
): boolean {
  let updated = mainComposerScope.updateIfCurrent(expected, patch)

  for (const [key, draft] of draftsBySession) {
    const index = attachmentOccurrenceIndex(draft.attachments, expected)

    if (index < 0) {
      continue
    }

    const attachments = [...draft.attachments]
    attachments[index] = { ...attachments[index]!, ...patch }
    draftsBySession.set(key, { ...draft, attachments })
    updated = true
  }

  return updated
}

/**
 * What each unsent draft would be called, keyed the same way its text is.
 *
 * A draft has no session to carry a title, so the tab showing it reads this
 * instead of the "New session" placeholder. Written from `stashSessionDraft`,
 * the one funnel every composer's text already flows through — the debounce
 * that persists a draft is the same beat that renames its tab, so typing costs
 * nothing extra. Only tabs showing a draft subscribe, and each selects its own
 * key, so a rename repaints one label rather than the strip.
 *
 * Seeded from the persisted texts: a draft left open across a restart comes
 * back already named.
 */
export const $draftTitles = atom<Record<string, string>>(
  Object.fromEntries(
    [...draftsBySession].map(([key, draft]) => [key, deriveDraftTitle(draft.text)]).filter(([, title]) => title)
  )
)

/** Read one draft's title out of the map — for a `useStoreSelector`, so a tab
 *  repaints on its OWN rename rather than on every draft's. */
export const draftTitleIn = (titles: Record<string, string>, scope: string | null | undefined): string =>
  titles[draftKey(scope)] ?? ''

export const draftTitleFor = (scope: string | null | undefined): string => draftTitleIn($draftTitles.get(), scope)

function publishDraftTitle(key: string, title: string): void {
  const current = $draftTitles.get()

  if ((current[key] ?? '') === title) {
    return
  }

  const next = { ...current }

  if (title) {
    next[key] = title
  } else {
    delete next[key]
  }

  $draftTitles.set(next)
}

/** A restored chip with the live-only fields this window still holds for it put
 *  back on top: the blobs, the upload staging and the occurrence identity that
 *  no snapshot carries. */
function withLiveFields(restored: ComposerAttachment, local: ComposerAttachment): ComposerAttachment {
  const { attachedSessionId, occurrenceId, previewUrl, thumbnailUrl, titlePreview, uploadState } = local

  return {
    ...restored,
    ...(attachedSessionId === undefined ? {} : { attachedSessionId }),
    ...(occurrenceId === undefined ? {} : { occurrenceId }),
    ...(previewUrl === undefined ? {} : { previewUrl }),
    ...(thumbnailUrl === undefined ? {} : { thumbnailUrl }),
    ...(titlePreview === undefined ? {} : { titlePreview }),
    ...(uploadState === undefined ? {} : { uploadState })
  }
}

/** One draft's chips after another window's write: see reloadPersistedDrafts. */
function mergeReloadedAttachments(local: ComposerAttachment[], incoming: ComposerAttachment[]): ComposerAttachment[] {
  const incomingById = new Map(incoming.map(restored => [restored.id, restored]))

  // The local chips a snapshot can speak for: persistable ones, up to the bound
  // persistDraftAttachments writes. It says nothing about the others.
  const representable = new Set(
    local
      .filter(attachment => persistableDraftAttachment(attachment))
      .slice(0, MAX_PERSISTED_ATTACHMENTS_PER_DRAFT)
      .map(attachment => attachment.id)
  )

  const kept = local.flatMap(attachment => {
    if (!representable.has(attachment.id)) {
      return [attachment]
    }

    const restored = incomingById.get(attachment.id)

    return restored ? [withLiveFields(restored, attachment)] : []
  })

  const keptIds = new Set(kept.map(attachment => attachment.id))

  return [...kept, ...incoming.filter(restored => !keptIds.has(restored.id))]
}

/**
 * Re-read the persisted drafts written by ANOTHER window into this one's map.
 *
 * Drafts are per-renderer state backed by shared localStorage, and the map
 * above is read exactly once at module load. Two windows on the same session
 * (HUD mode ⇄ the app window) therefore diverge the moment either one types:
 * whichever window mounted first keeps its stale copy forever, so text typed
 * in the HUD is simply gone when you return to the app.
 *
 * Merge, don't clobber. The incoming snapshot decides the text and which of
 * the chips it can carry exist: a chip removed in the other window is removed
 * here, so this window's next save cannot write it back, and a chip added there
 * appears here. This window keeps what no snapshot carries: the blobs, upload
 * state and occurrence of a chip that is still present, and the chips a
 * snapshot cannot hold at all (terminal chips, chips with nothing to restore
 * from, and any past the persisted bound).
 */
export function reloadPersistedDrafts(): void {
  const incoming = new Map(loadPersistedDraftTexts())

  for (const [key, draft] of incoming) {
    const local = draftsBySession.get(key)

    draftsBySession.set(key, {
      attachments: mergeReloadedAttachments(local?.attachments ?? [], draft.attachments),
      text: draft.text
    })
    publishDraftTitle(key, deriveDraftTitle(draft.text))
  }

  // A key that vanished from storage was cleared (sent) in the other window.
  for (const key of [...draftsBySession.keys()]) {
    if (!incoming.has(key)) {
      draftsBySession.delete(key)
      publishDraftTitle(key, '')
    }
  }
}

// localStorage `storage` events fire across Electron BrowserWindows of the
// same origin, so the other window's write is the sync signal. Either key: a
// chip added or removed with the text unchanged writes only the chip key.
if (typeof window !== 'undefined') {
  window.addEventListener('storage', event => {
    if (event.key === SESSION_DRAFTS_STORAGE_KEY || event.key === SESSION_DRAFT_ATTACHMENTS_STORAGE_KEY) {
      reloadPersistedDrafts()
    }
  })
}

/**
 * Push a composer's live text into the shared stash (`flush`), or repaint it
 * from the stash (`reload`).
 *
 * Both halves of the HUD handoff need this. The stash is the only draft state
 * two windows share, but a mounted composer only consults it when its session
 * scope changes — so entering HUD mode has to flush the app window's in-editor
 * text down to the stash before the HUD boots and reads it, and leaving has to
 * repaint the app's editor from whatever the HUD left behind (usually empty,
 * because the HUD sent it).
 *
 * Dispatched synchronously, unlike the focus bus: the flush must complete
 * before the HUD window is created.
 */
const DRAFT_SYNC_EVENT = 'hermes:composer-draft-sync'

export type ComposerDraftSyncMode = 'flush' | 'reload'

interface ComposerDraftSyncDetail {
  mode: ComposerDraftSyncMode
  target: string
}

export function requestComposerDraftSync(mode: ComposerDraftSyncMode, target = 'main'): void {
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent<ComposerDraftSyncDetail>(DRAFT_SYNC_EVENT, { detail: { mode, target } }))
  }
}

export function onComposerDraftSyncRequest(handler: (detail: ComposerDraftSyncDetail) => void): () => void {
  if (typeof window === 'undefined') {
    return () => undefined
  }

  const listener = (event: Event) => handler((event as CustomEvent<ComposerDraftSyncDetail>).detail)
  window.addEventListener(DRAFT_SYNC_EVENT, listener)

  return () => window.removeEventListener(DRAFT_SYNC_EVENT, listener)
}

/** A draft's chips in the form a reload can restore (no blobs, no terminal
 *  chips), capped at MAX_PERSISTED_ATTACHMENTS_PER_DRAFT. */
function persistedChipsOf(draft: SessionDraft): ComposerAttachment[] {
  return draft.attachments
    .flatMap(attachment => {
      const kept = persistableDraftAttachment(attachment)

      return kept ? [kept] : []
    })
    .slice(0, MAX_PERSISTED_ATTACHMENTS_PER_DRAFT)
}

/** The drafts a reload restores, MRU-bounded: any with text, or with a chip a
 *  reload can restore, so an attachment-only draft survives too (B3). Both
 *  stores below persist exactly these keys. */
function persistedDrafts(): [string, SessionDraft][] {
  return [...draftsBySession]
    .filter(([, draft]) => draft.text || persistedChipsOf(draft).length > 0)
    .slice(-MAX_PERSISTED_DRAFTS)
}

function persistDraftTexts() {
  try {
    const entries = persistedDrafts().map(([key, draft]) => [key, draft.text] as const)

    if (entries.length === 0) {
      window.localStorage.removeItem(SESSION_DRAFTS_STORAGE_KEY)
    } else {
      window.localStorage.setItem(SESSION_DRAFTS_STORAGE_KEY, JSON.stringify(Object.fromEntries(entries)))
    }
  } catch {
    // Best-effort only — quota/private-mode must never break typing.
  }
}

/** Mirrors persistDraftTexts: the same MRU-bounded drafts, text-bearing or
 *  attachment-only, only their persistable chips. A null write removes the key
 *  when nothing is staged. */
function persistDraftAttachments() {
  const entries = persistedDrafts().flatMap(([key, draft]) => {
    const staged = persistedChipsOf(draft)

    return staged.length > 0 ? [[key, staged] as const] : []
  })

  writeJson(SESSION_DRAFT_ATTACHMENTS_STORAGE_KEY, entries.length === 0 ? null : Object.fromEntries(entries))
}

export function stashSessionDraft(scope: string | null | undefined, text: string, attachments: ComposerAttachment[]) {
  const key = draftKey(scope)

  // Delete-then-set keeps MRU order for MAX_PERSISTED_DRAFTS eviction.
  draftsBySession.delete(key)

  if (text.trim() || attachments.length > 0) {
    draftsBySession.set(key, cloneDraft({ attachments, text }))
  } else if (key === NEW_SESSION_DRAFT_KEY) {
    // The fresh draft was sent or emptied — a restore notice has nothing left
    // to undo.
    $restoredDraftNotice.set(null)
  }

  persistDraftTexts()
  persistDraftAttachments()
  publishDraftTitle(key, deriveDraftTitle(text))
}

export function takeSessionDraft(scope: string | null | undefined): SessionDraft {
  const stashed = draftsBySession.get(draftKey(scope))

  return stashed ? cloneDraft(stashed) : EMPTY_SESSION_DRAFT
}

export const clearSessionDraft = (scope: string | null | undefined) => stashSessionDraft(scope, '', [])

/**
 * Move a stashed composer draft from one session key onto another.
 *
 * Auto-compression rotates the live stored tip id (root → continuation) while
 * the user may still be typing. Drafts keyed on the obsolete tip would otherwise
 * vanish from the composer when selection follows the new tip. A new chat is
 * stored under the pre-session key until its first session id arrives. No-op
 * unless the destination resolves, the keys differ, and the source has content. Does not overwrite a
 * non-empty destination draft.
 */
export function migrateSessionDraft(fromKey: string | null | undefined, toKey: string | null | undefined): boolean {
  const from = draftKey(fromKey)
  const to = draftKey(toKey)

  if (!toKey?.trim() || from === to) {
    return false
  }

  const source = draftsBySession.get(from)

  if (!source || (!source.text.trim() && source.attachments.length === 0)) {
    return false
  }

  const dest = draftsBySession.get(to)

  if (dest && (dest.text.trim() || dest.attachments.length > 0)) {
    return false
  }

  stashSessionDraft(toKey, source.text, source.attachments)
  clearSessionDraft(fromKey)

  return true
}

/**
 * The stored id the pre-session chat is about to be re-homed onto, announced
 * by the site that assigns it (first-send `session.create`, cold-start
 * resume-last-session) and consumed by the composer's scope swap.
 *
 * The swap cannot tell an assignment apart from the user opening another
 * session from a new chat — both flip the scope from the `__new__` bucket to
 * a concrete id — and only the assignment may carry the draft along: a
 * sidebar click keeps per-scope drafts where they were typed.
 */
let announcedNewSessionDraftKey: string | null = null

export function announceNewSessionDraftKey(toKey: string | null | undefined): void {
  announcedNewSessionDraftKey = toKey?.trim() || null
}

/** Consume the announcement. True when it named `toKey`; the `__new__` draft, if any, then moves there. */
export function adoptNewSessionDraft(toKey: string | null | undefined): boolean {
  const announced = announcedNewSessionDraftKey
  announcedNewSessionDraftKey = null

  if (!announced || announced !== toKey?.trim()) {
    return false
  }

  migrateSessionDraft(null, toKey)

  return true
}

/**
 * Recovery for the unsent text of a session that turned out to be GONE
 * (#111868): deleted, or a stale id from a wiped / renamed backend.
 *
 * The resume path already drops such a window to a fresh draft without
 * toasting or looping (62af32efe7c, bounded by `goneSessionVerdict`). The
 * composer's draft stash is keyed per stored session, so the text the user
 * typed into the dead id is not lost — but nothing will ever open that key
 * again, so it is invisible. The gone verdict announces the dead key here;
 * the composer's scope swap (concrete id → the `__new__` bucket) consumes
 * it AFTER the outgoing cleanup stashed the live editor text, so even
 * keystrokes still inside the persist debounce ride along.
 *
 * Offer, don't hijack: the fresh draft is seeded and an inline notice with
 * Undo is published — no navigation, no focus steal, no toast. Fires once:
 * the source key is cleared by the move, so re-opening the dead id later
 * finds nothing to restore.
 */
let announcedGoneSessionDraftKey: string | null = null

export function announceGoneSessionDraft(fromKey: string | null | undefined): void {
  announcedGoneSessionDraftKey = fromKey?.trim() || null
}

/**
 * Consume the announcement when a composer enters the fresh-draft scope.
 * Moves the dead key's draft into the `__new__` bucket and publishes the
 * notice. Declines (no notice) when nothing was announced, the key holds no
 * text, or the user is already composing a new chat — never clobber what
 * they are typing. Keyed on the announcement, not on the composer observing
 * an id → fresh transition: the composer can remount across the drop (a
 * loading route mounts no composer), so the dead scope may never have been
 * this instance's previous scope.
 */
export function adoptGoneSessionDraft(): boolean {
  const announced = announcedGoneSessionDraftKey
  announcedGoneSessionDraftKey = null

  if (!announced) {
    return false
  }

  const source = draftsBySession.get(draftKey(announced))

  if (!source?.text.trim()) {
    return false
  }

  const dest = draftsBySession.get(NEW_SESSION_DRAFT_KEY)

  if (dest && (dest.text.trim() || dest.attachments.length > 0)) {
    return false
  }

  const { attachments, text } = source
  stashSessionDraft(null, text, attachments)
  clearSessionDraft(announced)
  $restoredDraftNotice.set({ fromKey: announced, text })

  return true
}

export function dismissRestoredDraftNotice(): void {
  $restoredDraftNotice.set(null)
}

/**
 * Undo the restore: put the text back under the dead key (where it was,
 * still recoverable by the same path) and empty the fresh draft. Only while
 * the live text is still exactly what was restored — once the user has
 * edited it, Undo would destroy their work, so it only dismisses the notice.
 * Returns whether the fresh draft was emptied (the caller repaints).
 */
export function undoRestoredDraft(liveText: string): boolean {
  const notice = $restoredDraftNotice.get()
  $restoredDraftNotice.set(null)

  if (!notice || liveText !== notice.text) {
    return false
  }

  const current = draftsBySession.get(NEW_SESSION_DRAFT_KEY)
  stashSessionDraft(notice.fromKey, notice.text, current?.attachments ?? [])
  clearSessionDraft(null)

  return true
}

export function setComposerDraft(value: string) {
  $composerDraft.set(value)
}

export function appendComposerDraft(value: string) {
  const text = value.trim()

  if (!text) {
    return
  }

  const current = $composerDraft.get()
  const separator = current && !current.endsWith('\n') ? '\n\n' : ''

  $composerDraft.set(`${current}${separator}${text}`)
}

export function appendComposerInline(value: string) {
  const text = value.trim()

  if (!text) {
    return
  }

  const current = $composerDraft.get().trimEnd()
  const separator = current ? ' ' : ''

  $composerDraft.set(`${current}${separator}${text}`)
}

export function clearComposerDraft() {
  $composerDraft.set('')
}

// Main-scope conveniences — the names the app has always used.
export const addComposerAttachment = (attachment: ComposerAttachment) => mainComposerScope.add(attachment)
export const removeComposerAttachment = (id: string) => mainComposerScope.remove(id)

/** Replace an existing attachment in place by id. No-op (returns false) when the
 * id is gone — e.g. the user removed the chip while an eager upload was still in
 * flight, so a late success must NOT resurrect it. Use this instead of
 * addComposerAttachment for async results that may land after a removal. */
export const updateComposerAttachment = (attachment: ComposerAttachment) => mainComposerScope.update(attachment)

export const clearComposerAttachments = () => mainComposerScope.clear()

/** Update only the upload state of an existing attachment (no-op if it's gone,
 * e.g. the user removed it mid-upload). Pass `undefined` to clear it. */
export const setComposerAttachmentUploadState = (id: string, uploadState?: ComposerAttachment['uploadState']) =>
  mainComposerScope.setUploadState(id, uploadState)

const TERMINAL_REF_RE = /@terminal:(`[^`\n]+`|"[^"\n]+"|'[^'\n]+'|\S+)/g

function unquoteRefValue(raw: string) {
  const head = raw[0]
  const tail = raw[raw.length - 1]
  const quoted = (head === '`' && tail === '`') || (head === '"' && tail === '"') || (head === "'" && tail === "'")

  return (quoted ? raw.slice(1, -1) : raw).replace(/[,.;!?]+$/, '').trim()
}

function terminalLabelsFromDraft(draft: string) {
  const labels: string[] = []
  const seen = new Set<string>()

  for (const match of draft.matchAll(TERMINAL_REF_RE)) {
    const label = unquoteRefValue(match[1] || '')

    if (!label || seen.has(label)) {
      continue
    }

    seen.add(label)
    labels.push(label)
  }

  return labels
}

export function setComposerTerminalSelection(label: string, text: string) {
  const nextLabel = label.trim()
  const nextText = text.trim()

  if (!nextLabel || !nextText) {
    return
  }

  const current = $composerTerminalSelections.get()

  if (current[nextLabel] === nextText) {
    return
  }

  $composerTerminalSelections.set({
    ...current,
    [nextLabel]: nextText
  })
}

export function reconcileComposerTerminalSelections(draft: string) {
  const current = $composerTerminalSelections.get()
  const labels = new Set(terminalLabelsFromDraft(draft))
  let changed = false
  const next: Record<string, string> = {}

  for (const [label, text] of Object.entries(current)) {
    if (!labels.has(label)) {
      changed = true

      continue
    }

    next[label] = text
  }

  if (changed) {
    $composerTerminalSelections.set(next)
  }
}

export function terminalContextBlocksFromDraft(draft: string) {
  const labels = terminalLabelsFromDraft(draft)

  if (labels.length === 0) {
    return []
  }

  const selections = $composerTerminalSelections.get()

  return labels.flatMap(label => {
    const text = selections[label]?.trim()

    if (!text) {
      return []
    }

    return `\`\`\`terminal\n${text}\n\`\`\``
  })
}

export function clearComposerTerminalSelections() {
  if (Object.keys($composerTerminalSelections.get()).length === 0) {
    return
  }

  $composerTerminalSelections.set({})
}

function upsertAttachment(attachments: ComposerAttachment[], attachment: ComposerAttachment) {
  const index = attachments.findIndex(item => item.id === attachment.id)

  if (index < 0) {
    return [...attachments, attachment]
  }

  const next = [...attachments]
  next[index] = attachment

  return next
}
