import { afterEach, describe, expect, it, vi } from 'vitest'

import {
  $composerAttachments,
  $restoredDraftNotice,
  $voiceConversationStartRequest,
  addComposerAttachment,
  adoptGoneSessionDraft,
  announceGoneSessionDraft,
  clearSessionDraft,
  type ComposerAttachment,
  createComposerAttachmentOccurrenceId,
  createComposerAttachmentScope,
  migrateSessionDraft,
  reloadPersistedDrafts,
  removeComposerAttachment,
  requestVoiceConversationStart,
  SESSION_DRAFT_ATTACHMENTS_STORAGE_KEY,
  SESSION_DRAFTS_STORAGE_KEY,
  stashSessionDraft,
  takeSessionDraft,
  takeVoiceConversationStart,
  undoRestoredDraft,
  updateComposerAttachment
} from './composer'

describe('voice conversation start requests', () => {
  it('latches each request until the main composer consumes it once', () => {
    requestVoiceConversationStart()
    const first = $voiceConversationStartRequest.get()

    expect(takeVoiceConversationStart(first)).toBe(true)
    expect(takeVoiceConversationStart(first)).toBe(false)

    requestVoiceConversationStart()
    expect(takeVoiceConversationStart($voiceConversationStartRequest.get())).toBe(true)
  })
})

function attachment(overrides: Partial<ComposerAttachment> & Pick<ComposerAttachment, 'id'>): ComposerAttachment {
  return { kind: 'file', label: 'doc.pdf', ...overrides }
}

describe('updateComposerAttachment', () => {
  afterEach(() => {
    $composerAttachments.set([])
  })

  it('replaces an existing attachment in place', () => {
    addComposerAttachment(attachment({ id: 'file:a', uploadState: 'uploading' }))

    const updated = updateComposerAttachment(attachment({ id: 'file:a', attachedSessionId: 'sess-1' }))

    expect(updated).toBe(true)
    const current = $composerAttachments.get()
    expect(current).toHaveLength(1)
    expect(current[0]?.attachedSessionId).toBe('sess-1')
    expect(current[0]?.uploadState).toBeUndefined()
  })

  it('does NOT resurrect an attachment the user removed mid-upload', () => {
    // Drop → eager upload starts → user removes the chip → upload resolves.
    // The late success must not re-add the removed attachment.
    addComposerAttachment(attachment({ id: 'file:a', uploadState: 'uploading' }))
    removeComposerAttachment('file:a')

    const updated = updateComposerAttachment(attachment({ id: 'file:a', attachedSessionId: 'sess-1' }))

    expect(updated).toBe(false)
    expect($composerAttachments.get()).toHaveLength(0)
  })

  it('updates only the exact attachment occurrence captured before an async operation', () => {
    const scope = createComposerAttachmentScope()

    const first = attachment({
      id: 'image:a',
      kind: 'image',
      occurrenceId: createComposerAttachmentOccurrenceId(),
      path: '/tmp/a.png'
    })

    const replacement = attachment({
      id: 'image:a',
      kind: 'image',
      occurrenceId: createComposerAttachmentOccurrenceId(),
      path: '/tmp/a.png'
    })

    scope.add(first)
    scope.remove(first.id)
    scope.add(replacement)

    expect(scope.updateIfCurrent(first, { thumbnailUrl: 'data:image/png;base64,stale' })).toBe(false)
    expect(scope.$attachments.get()).toEqual([replacement])
    expect(scope.updateIfCurrent(replacement, { thumbnailUrl: 'data:image/png;base64,current' })).toBe(true)
    expect(scope.$attachments.get()[0]?.thumbnailUrl).toBe('data:image/png;base64,current')
  })

  it('recognizes the same attachment occurrence after a session-draft clone', () => {
    const scope = createComposerAttachmentScope()

    const original = attachment({
      id: 'image:draft',
      kind: 'image',
      occurrenceId: createComposerAttachmentOccurrenceId(),
      path: '/tmp/draft.png'
    })

    stashSessionDraft('session-a', '', [original])
    const restored = takeSessionDraft('session-a').attachments[0]!
    scope.add(restored)

    expect(restored).not.toBe(original)
    expect(scope.updateIfCurrent(original, { thumbnailUrl: 'data:image/png;base64,current' })).toBe(true)
    expect(scope.$attachments.get()[0]?.thumbnailUrl).toBe('data:image/png;base64,current')
    clearSessionDraft('session-a')
  })

  it('merges concurrent staging fields without discarding an existing thumbnail', () => {
    const scope = createComposerAttachmentScope()

    const original = attachment({
      id: 'image:staging',
      kind: 'image',
      occurrenceId: createComposerAttachmentOccurrenceId(),
      path: 'C:\\Users\\alice\\Pictures\\photo.png'
    })

    scope.add(original)
    expect(scope.updateIfCurrent(original, { thumbnailUrl: 'data:image/png;base64,current' })).toBe(true)
    expect(
      scope.updateIfCurrent(original, {
        attachedSessionId: 'session-1',
        path: '/root/.hermes/attachments/photo.png',
        uploadState: undefined
      })
    ).toBe(true)

    expect(scope.$attachments.get()[0]).toMatchObject({
      attachedSessionId: 'session-1',
      path: '/root/.hermes/attachments/photo.png',
      thumbnailUrl: 'data:image/png;base64,current'
    })
  })

  it('removes submitted occurrences while preserving unrelated attachments', () => {
    const scope = createComposerAttachmentScope()

    const submitted = attachment({
      id: 'image:submitted',
      kind: 'image',
      occurrenceId: 'occurrence-submitted'
    })

    const other = attachment({ id: 'file:other', occurrenceId: 'occurrence-other' })

    scope.add(submitted)
    scope.add(other)
    scope.removeOccurrences([submitted])

    expect(scope.$attachments.get()).toEqual([other])
  })

  it('preserves a same-id replacement of a submitted occurrence', () => {
    const scope = createComposerAttachmentScope()

    const submitted = attachment({
      id: 'image:submitted',
      kind: 'image',
      occurrenceId: 'occurrence-submitted'
    })

    const replacement = attachment({
      ...submitted,
      occurrenceId: 'occurrence-replacement'
    })

    scope.add(replacement)
    scope.removeOccurrences([submitted])

    expect(scope.$attachments.get()).toEqual([replacement])
  })

  it('preserves a newer same-id legacy attachment and still emits on successful cleanup', () => {
    const scope = createComposerAttachmentScope()
    const submitted = attachment({ id: 'url:https://example.com', kind: 'url', label: 'old' })
    const replacement = attachment({ id: submitted.id, kind: 'url', label: 'new' })
    const listener = vi.fn()
    const unlisten = scope.$attachments.listen(listener)

    scope.add(submitted)
    scope.remove(submitted.id)
    scope.add(replacement)
    listener.mockClear()

    scope.removeOccurrences([submitted])

    expect(scope.$attachments.get()).toEqual([replacement])
    expect(listener).toHaveBeenCalledTimes(1)
    unlisten()
  })

  it('removes the exact submitted legacy attachment', () => {
    const scope = createComposerAttachmentScope()
    const submitted = attachment({ id: 'url:https://example.com', kind: 'url' })

    scope.add(submitted)
    scope.removeOccurrences([submitted])

    expect(scope.$attachments.get()).toEqual([])
  })
})

describe('session drafts', () => {
  afterEach(() => {
    for (const scope of ['session-a', 'session-b', null]) {
      clearSessionDraft(scope)
    }

    window.localStorage.clear()
  })

  it('keeps drafts isolated per session scope', () => {
    stashSessionDraft('session-a', 'draft a', [])
    stashSessionDraft('session-b', 'draft b', [attachment({ id: 'image:b', kind: 'image' })])

    expect(takeSessionDraft('session-a')).toEqual({ attachments: [], text: 'draft a' })
    expect(takeSessionDraft('session-b').text).toBe('draft b')
    expect(takeSessionDraft('session-b').attachments.map(a => a.id)).toEqual(['image:b'])
  })

  it('scopes the unsaved new-session draft separately from real sessions', () => {
    stashSessionDraft(null, 'new chat draft', [])
    stashSessionDraft('session-a', 'session draft', [])

    expect(takeSessionDraft(null).text).toBe('new chat draft')
    expect(takeSessionDraft(undefined).text).toBe('new chat draft')
    expect(takeSessionDraft('session-a').text).toBe('session draft')
  })

  it('persists draft text (not attachments) to localStorage', () => {
    stashSessionDraft('session-a', 'survives reload', [attachment({ id: 'file:a' })])

    const persisted = JSON.parse(window.localStorage.getItem(SESSION_DRAFTS_STORAGE_KEY) ?? '{}') as Record<
      string,
      string
    >

    expect(persisted['session-a']).toBe('survives reload')
  })

  it('evicts empty drafts instead of leaving stale entries behind', () => {
    stashSessionDraft('session-a', 'saved', [])
    stashSessionDraft('session-a', '   ', [])

    expect(takeSessionDraft('session-a')).toEqual({ attachments: [], text: '' })
  })

  it('clears a stashed draft after an accepted submit', () => {
    stashSessionDraft('session-a', 'sent prompt', [attachment({ id: 'file:a' })])
    clearSessionDraft('session-a')

    expect(takeSessionDraft('session-a')).toEqual({ attachments: [], text: '' })
  })

  it('returns clones so callers cannot mutate the stash', () => {
    stashSessionDraft('session-a', 'draft', [attachment({ id: 'file:a' })])

    const taken = takeSessionDraft('session-a')
    taken.attachments[0]!.label = 'mutated'

    expect(takeSessionDraft('session-a').attachments[0]?.label).toBe('doc.pdf')
  })

  it('restores a gone session draft only into an EMPTY fresh chat, and Undo puts it back where it was (#111868)', () => {
    // Never clobber what the user is already typing in the new chat.
    stashSessionDraft('session-a', 'from the dead session', [])
    stashSessionDraft(null, 'already composing here', [])
    announceGoneSessionDraft('session-a')

    expect(adoptGoneSessionDraft()).toBe(false)
    expect($restoredDraftNotice.get()).toBeNull()
    expect(takeSessionDraft(null).text).toBe('already composing here')
    expect(takeSessionDraft('session-a').text).toBe('from the dead session')

    // Empty fresh chat → restored; Undo (text untouched) returns it to the
    // dead key, so the same recovery path can find it again later.
    clearSessionDraft(null)
    announceGoneSessionDraft('session-a')

    expect(adoptGoneSessionDraft()).toBe(true)
    expect(takeSessionDraft(null).text).toBe('from the dead session')
    expect(undoRestoredDraft('from the dead session')).toBe(true)
    expect(takeSessionDraft(null).text).toBe('')
    expect(takeSessionDraft('session-a').text).toBe('from the dead session')
    expect($restoredDraftNotice.get()).toBeNull()

    // Once the user has edited the restored text, Undo would destroy their
    // work: it only dismisses.
    announceGoneSessionDraft('session-a')
    adoptGoneSessionDraft()

    expect(undoRestoredDraft('from the dead session, edited')).toBe(false)
    expect(takeSessionDraft(null).text).toBe('from the dead session')
  })

  it('migrates a tip-keyed draft onto the post-compression tip', () => {
    const tipBefore = '20260720_062637_ad96b3'
    const tipAfter = '20260720_071049_a28905'

    stashSessionDraft(tipBefore, 'half typed while thinking', [])

    expect(migrateSessionDraft(tipBefore, tipAfter)).toBe(true)
    expect(takeSessionDraft(tipAfter).text).toBe('half typed while thinking')
    expect(takeSessionDraft(tipBefore).text).toBe('')

    clearSessionDraft(tipAfter)
  })

  it('does not overwrite a destination draft or its attachments during migration', () => {
    const destinationAttachment = attachment({ id: 'file:destination' })
    stashSessionDraft(null, 'new chat draft', [attachment({ id: 'file:source' })])
    stashSessionDraft('to', 'already typed on new tip', [destinationAttachment])

    expect(migrateSessionDraft(null, 'to')).toBe(false)
    expect(takeSessionDraft('to').text).toBe('already typed on new tip')
    expect(takeSessionDraft('to').attachments).toEqual([destinationAttachment])
    expect(takeSessionDraft(null).text).toBe('new chat draft')

    clearSessionDraft(null)
    clearSessionDraft('to')
  })

  it('keeps staged attachment chips across a relaunch, not just the text', async () => {
    stashSessionDraft('session-a', 'read these', [attachment({ id: 'file:a', path: '/w/a.pdf' })])

    vi.resetModules()
    const relaunched = await import('./composer')
    const restored = relaunched.takeSessionDraft('session-a')

    expect(restored.text).toBe('read these')
    expect(restored.attachments).toHaveLength(1)
    expect(restored.attachments[0]?.path).toBe('/w/a.pdf')
  })

  it('drops upload state and the gateway staging ref so a restored chip re-stages on the next send', async () => {
    stashSessionDraft('session-a', 'still uploading', [
      attachment({ attachedSessionId: 'dead-session', id: 'file:a', path: '/w/a.pdf', uploadState: 'uploading' })
    ])

    vi.resetModules()
    const relaunched = await import('./composer')
    const [restored] = relaunched.takeSessionDraft('session-a').attachments

    expect(restored?.path).toBe('/w/a.pdf')
    expect(restored?.attachedSessionId).toBeUndefined()
    expect(restored?.uploadState).toBeUndefined()
  })

  it('never persists preview or thumbnail data URLs', async () => {
    stashSessionDraft('session-a', 'look at this', [
      attachment({
        id: 'image:a',
        kind: 'image',
        path: '/w/shot.png',
        previewUrl: 'data:image/png;base64,BBBB',
        thumbnailUrl: 'data:image/png;base64,AAAA'
      })
    ])

    const stored = window.localStorage.getItem(SESSION_DRAFT_ATTACHMENTS_STORAGE_KEY)

    // The chips have their own key, and no blob crosses the quota boundary into it.
    expect(stored).toEqual(expect.any(String))
    expect(stored).not.toContain('data:')

    vi.resetModules()
    const relaunched = await import('./composer')
    const [restored] = relaunched.takeSessionDraft('session-a').attachments

    expect(restored?.path).toBe('/w/shot.png')
    expect(restored?.thumbnailUrl).toBeUndefined()
    expect(restored?.previewUrl).toBeUndefined()
  })

  it('restores nothing and throws nothing when the stored attachments are corrupt', async () => {
    window.localStorage.setItem(SESSION_DRAFTS_STORAGE_KEY, JSON.stringify({ 'session-a': 'text survives' }))
    window.localStorage.setItem(SESSION_DRAFT_ATTACHMENTS_STORAGE_KEY, '{"session-a": "not-a-list"')

    vi.resetModules()
    const relaunching = import('./composer')

    await expect(relaunching).resolves.toBeDefined()

    const relaunched = await relaunching

    expect(relaunched.takeSessionDraft('session-a').text).toBe('text survives')
    expect(relaunched.takeSessionDraft('session-a').attachments).toEqual([])
  })

  it('bounds the chips it keeps per draft and skips terminal chips', async () => {
    const terminal = attachment({ id: 'terminal:build', kind: 'terminal', refText: 'build' })
    const files = Array.from({ length: 15 }, (_, index) => attachment({ id: `file:${index}`, path: `/w/${index}.txt` }))

    // The terminal chip goes first, so only the kind rule (not the bound) can keep it out.
    stashSessionDraft('session-a', 'lots of files', [terminal, ...files])

    vi.resetModules()
    const relaunched = await import('./composer')
    const restored = relaunched.takeSessionDraft('session-a').attachments

    expect(restored).toHaveLength(12)
    expect(restored.some(chip => chip.kind === 'terminal')).toBe(false)
  })

  it('drops a chip another window removed instead of resurrecting it on the next save', async () => {
    const kept = attachment({ id: 'file:b', path: '/w/b.pdf' })

    stashSessionDraft('session-a', 'shared draft', [attachment({ id: 'file:a', path: '/w/a.pdf' }), kept])

    // The other window removes file:a from the same draft and saves.
    vi.resetModules()
    const otherWindow = await import('./composer')
    otherWindow.stashSessionDraft('session-a', 'shared draft', [kept])

    reloadPersistedDrafts()

    expect(takeSessionDraft('session-a').attachments.map(chip => chip.id)).toEqual(['file:b'])

    // This window's next save must not write the removed chip back for the next launch.
    stashSessionDraft('session-a', 'shared draft', takeSessionDraft('session-a').attachments)
    vi.resetModules()
    const relaunched = await import('./composer')

    expect(relaunched.takeSessionDraft('session-a').attachments.map(chip => chip.id)).toEqual(['file:b'])
  })

  it('keeps the live blobs and upload state of a chip both windows still hold', async () => {
    const thumbnailUrl = 'data:image/png;base64,AAAA'
    const image = attachment({ id: 'image:a', kind: 'image', path: '/w/a.png', thumbnailUrl, uploadState: 'uploading' })

    stashSessionDraft('session-a', 'shared draft', [image, attachment({ id: 'file:b', path: '/w/b.pdf' })])

    // The other window keeps the image, drops file:b and edits the text; its snapshot carries no blob or upload state.
    vi.resetModules()
    const otherWindow = await import('./composer')
    const [restoredImage] = otherWindow.takeSessionDraft('session-a').attachments
    otherWindow.stashSessionDraft('session-a', 'shared draft, edited', restoredImage ? [restoredImage] : [])

    reloadPersistedDrafts()

    const draft = takeSessionDraft('session-a')

    expect(draft.text).toBe('shared draft, edited')
    expect(draft.attachments.map(chip => chip.id)).toEqual(['image:a'])
    expect(draft.attachments[0]?.path).toBe('/w/a.png')
    expect(draft.attachments[0]?.thumbnailUrl).toBe(thumbnailUrl)
    expect(draft.attachments[0]?.uploadState).toBe('uploading')
  })

  it('picks up a chip another window added to the same draft', async () => {
    stashSessionDraft('session-a', 'shared draft', [attachment({ id: 'file:a', path: '/w/a.pdf' })])

    vi.resetModules()
    const otherWindow = await import('./composer')
    otherWindow.stashSessionDraft('session-a', 'shared draft', [
      ...otherWindow.takeSessionDraft('session-a').attachments,
      attachment({ id: 'file:c', path: '/w/c.pdf' })
    ])

    reloadPersistedDrafts()

    expect(takeSessionDraft('session-a').attachments.map(chip => chip.id)).toEqual(['file:a', 'file:c'])
  })

  it('reloads when another window changes only the chips, with the text unchanged', async () => {
    stashSessionDraft('session-a', 'shared draft', [attachment({ id: 'file:a', path: '/w/a.pdf' })])

    // The other window removes the chip and saves: only the chip key changes.
    vi.resetModules()
    const otherWindow = await import('./composer')
    otherWindow.stashSessionDraft('session-a', 'shared draft', [])
    window.dispatchEvent(new StorageEvent('storage', { key: SESSION_DRAFT_ATTACHMENTS_STORAGE_KEY }))

    expect(takeSessionDraft('session-a')).toEqual({ attachments: [], text: 'shared draft' })
  })

  it('keeps the chips no snapshot can carry: terminal chips and any past the persisted bound', async () => {
    const terminal = attachment({ id: 'terminal:build', kind: 'terminal', refText: 'build' })
    const files = Array.from({ length: 13 }, (_, index) => attachment({ id: `file:${index}`, path: `/w/${index}.txt` }))

    stashSessionDraft('session-a', 'shared draft', [terminal, ...files])

    // The other window holds the draft as restored (12 chips, no terminal chip) and saves it unchanged.
    vi.resetModules()
    const otherWindow = await import('./composer')
    otherWindow.stashSessionDraft('session-a', 'shared draft', otherWindow.takeSessionDraft('session-a').attachments)

    reloadPersistedDrafts()

    expect(takeSessionDraft('session-a').attachments.map(chip => chip.id)).toEqual([
      'terminal:build',
      ...files.map(file => file.id)
    ])
  })

  // B3: a draft holding only attachments must survive a reload, as a text draft does.
  it('persists an attachment-only draft and restores its chips with empty text after a reload (B3)', async () => {
    stashSessionDraft('session-a', '', [attachment({ id: 'file:a', path: '/w/a.pdf' })])

    const stored = JSON.parse(window.localStorage.getItem(SESSION_DRAFT_ATTACHMENTS_STORAGE_KEY) ?? 'null') as Record<
      string,
      ComposerAttachment[]
    > | null

    // The chip itself is written to the attachments store, not only kept in memory.
    expect(stored?.['session-a']?.map(chip => chip.id)).toEqual(['file:a'])

    // A rehydrate from storage (the cross-window reload path) keeps the draft.
    reloadPersistedDrafts()

    expect(takeSessionDraft('session-a').text).toBe('')
    expect(takeSessionDraft('session-a').attachments.map(chip => chip.id)).toEqual(['file:a'])

    // So does a relaunch, which rebuilds every draft from storage.
    vi.resetModules()
    const relaunched = await import('./composer')
    const restored = relaunched.takeSessionDraft('session-a')

    expect(restored.text).toBe('')
    expect(restored.attachments.map(chip => chip.id)).toEqual(['file:a'])
    expect(restored.attachments[0]?.path).toBe('/w/a.pdf')
  })

  it('does not bring an attachment-only draft back once its chips are cleared (B3 guard)', async () => {
    stashSessionDraft('session-a', '', [attachment({ id: 'file:a', path: '/w/a.pdf' })])
    clearSessionDraft('session-a')

    reloadPersistedDrafts()

    expect(takeSessionDraft('session-a')).toEqual({ attachments: [], text: '' })

    vi.resetModules()
    const relaunched = await import('./composer')

    expect(relaunched.takeSessionDraft('session-a')).toEqual({ attachments: [], text: '' })
  })

  it('writes no empty draft entry for a draft whose only chips cannot be restored (B3 guard)', () => {
    stashSessionDraft('session-a', '', [attachment({ id: 'terminal:build', kind: 'terminal', refText: 'build' })])

    const texts = JSON.parse(window.localStorage.getItem(SESSION_DRAFTS_STORAGE_KEY) ?? '{}') as Record<string, string>

    const chips = JSON.parse(window.localStorage.getItem(SESSION_DRAFT_ATTACHMENTS_STORAGE_KEY) ?? '{}') as Record<
      string,
      unknown
    >

    expect('session-a' in texts).toBe(false)
    expect('session-a' in chips).toBe(false)
  })
})
