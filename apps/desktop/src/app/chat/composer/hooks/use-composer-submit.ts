import { SLASH_COMMAND_RE } from '@hermes/shared'
import { type RefObject, useLayoutEffect, useRef } from 'react'

import { usePaneVisible } from '@/components/pane-shell/pane-visibility'
import { triggerHaptic } from '@/lib/haptics'
import { nextSubmitTraceId, submitTrace } from '@/lib/submit-trace'
import { hasClarifyRequest, skipClarifyRequest } from '@/store/clarify'
import { clearSessionDraft, type ComposerAttachment, type SessionDraft, takeSessionDraft } from '@/store/composer'
import { resetBrowseState } from '@/store/composer-input-history'
import { enqueueQueuedPrompt, type QueuedPromptEntry } from '@/store/composer-queue'
import { hasConnectionRequest, skipConnectionRequest } from '@/store/connection-request'
import { hasBlockingPromptRequest } from '@/store/prompts'

import { cloneAttachments, type QueueEditState } from '../composer-utils'
import { onComposerSubmitRequest } from '../focus'
import { pathifyRefs } from '../path-refs'
import { composerPlainText } from '../rich-editor'
import { useComposerScope, useComposerSurfaceId } from '../scope'
import type { ChatBarProps } from '../types'

import type { ComposerNewChat } from './use-composer-draft'

interface UseComposerSubmitArgs {
  activeQueueSessionKey: string | null
  activeQueueSessionKeyRef: RefObject<string | null>
  attachments: ComposerAttachment[]
  busy: boolean
  compacting: boolean
  clearDraft: () => void
  disabled: boolean
  draftRef: RefObject<string>
  drainNextQueued: () => Promise<boolean>
  editorRef: RefObject<HTMLDivElement | null>
  exitQueuedEdit: (action: 'cancel' | 'save') => boolean
  focusInput: () => void
  inputDisabled: boolean
  loadIntoComposer: (text: string, attachments: ComposerAttachment[]) => void
  newChatRef: RefObject<ComposerNewChat>
  onCancel: ChatBarProps['onCancel']
  onSteer: ChatBarProps['onSteer']
  onSteerHidden: ChatBarProps['onSteerHidden']
  onSubmit: ChatBarProps['onSubmit']
  queueCurrentDraft: () => boolean
  queueEdit: QueueEditState | null
  queuedPrompts: QueuedPromptEntry[]
  sessionId: string | null | undefined
  setComposerText: (value: string) => void
  stashAt: (scope: string | null, text?: string, attachments?: ComposerAttachment[]) => void
}

// Refused words first, a blank line, then whatever was written or attached since: never one over the other.
const mergeUnsent = (unsent: SessionDraft, newer: SessionDraft): SessionDraft => ({
  attachments: [...unsent.attachments, ...newer.attachments.filter(a => !unsent.attachments.some(u => u.id === a.id))],
  text: newer.text.trim() ? `${unsent.text}\n\n${newer.text}` : unsent.text
})

/**
 * The composer's submit engine — the orchestration seam where the draft and
 * queue meet. `submitDraft` is the one decision tree (queue-edit save · slash-
 * now-while-busy · queue · drain · send · stop); `dispatchSubmit` is the shared
 * send-with-restore primitive (re-loads + re-stashes the draft if the gateway
 * rejects, so nothing is ever lost); `steerDraft` redirects the live turn. Reads
 * the draft + queue APIs; owns no state of its own beyond the stable
 * external-submit listener ref.
 */
export function useComposerSubmit({
  activeQueueSessionKey,
  activeQueueSessionKeyRef,
  attachments,
  busy,
  compacting,
  clearDraft,
  disabled,
  draftRef,
  drainNextQueued,
  editorRef,
  exitQueuedEdit,
  focusInput,
  inputDisabled,
  loadIntoComposer,
  newChatRef,
  onCancel,
  onSteer,
  onSteerHidden,
  onSubmit,
  queueCurrentDraft,
  queueEdit,
  queuedPrompts,
  sessionId,
  setComposerText,
  stashAt
}: UseComposerSubmitArgs) {
  const paneVisible = usePaneVisible()
  const scope = useComposerScope()
  const surfaceId = useComposerSurfaceId()

  // One preservation rule for a send or steer the gateway did not take (Codex BLK-1): its words come back without
  // overwriting anything typed or attached since, and only into the chat they were typed in. That chat is the
  // captured scope; for a new chat (captured as `null`) it is the stored id THAT chat was re-homed onto meanwhile,
  // read from this composer's own per-new-chat object. A stored id another new chat or another composer was
  // re-homed onto is a different chat (D1). A new chat that never got a stored id here (one left mid-create, which
  // closes its session) has no home but the shared pre-session draft, which any new chat on screen is editing.
  // If the home is on screen the words merge into the editor (a stash-only write there would be overwritten by
  // that editor's own persistence); otherwise the session on screen is left alone and they are stashed under the
  // home, ahead of what was stashed there since. Returns what it did, for the trace.
  const restoreUnsent = (
    capturedScope: string | null,
    capturedChat: ComposerNewChat,
    unsent: SessionDraft
  ): 'merged' | 'repainted' | 'stashed' => {
    const current = activeQueueSessionKeyRef.current ?? null
    const home = capturedScope ?? capturedChat.storedKey

    if (current !== home) {
      const stashed = mergeUnsent(unsent, takeSessionDraft(home))
      stashAt(home, stashed.text, stashed.attachments)

      return 'stashed'
    }

    const editor = editorRef.current

    const live: SessionDraft = {
      attachments: scope.attachments.$attachments.get(),
      text: editor ? composerPlainText(editor) : draftRef.current
    }

    const restored = mergeUnsent(unsent, live)
    loadIntoComposer(restored.text, restored.attachments)
    stashAt(current, restored.text, restored.attachments)

    return live.text.trim().length > 0 || live.attachments.length > 0 ? 'merged' : 'repainted'
  }

  // Shared send primitive: fire onSubmit, and if the gateway rejects (accepted
  // === false) or throws, re-load + re-stash the draft so the words survive.
  const dispatchSubmit = (
    text: string,
    attachments?: ComposerAttachment[],
    displayKind?: 'hidden',
    traceId: string = nextSubmitTraceId()
  ) => {
    const submittedScope = activeQueueSessionKeyRef.current
    const submittedChat = newChatRef.current
    const submittedAttachments = attachments ?? []
    const traceOpts = { submitTraceId: traceId }

    // A hidden submit is machine text (a setup note, never something the user typed), so a rejection drops it
    // instead of loading it into the draft. Anything else comes back through restoreUnsent, under the scope and
    // new chat captured at dispatch (#54527).
    const rejected = () =>
      displayKind
        ? undefined
        : restoreUnsent(submittedScope, submittedChat, { attachments: submittedAttachments, text })

    // A synchronous throw from onSubmit lands in .catch like an asynchronous rejection.
    void new Promise<boolean>(resolve =>
      resolve(
        attachments
          ? onSubmit(text, {
              attachments,
              composerScope: submittedScope,
              ...traceOpts,
              ...(displayKind ? { displayKind } : {})
            })
          : onSubmit(text, { composerScope: submittedScope, ...traceOpts, ...(displayKind ? { displayKind } : {}) })
      )
    )
      .then(accepted => {
        const restore = accepted === false ? rejected() : undefined
        submitTrace('composer.result', {
          traceId,
          accepted: accepted !== false,
          restoredDraft: accepted === false && !displayKind,
          ...(restore ? { restore } : {})
        })

        if (accepted !== false) {
          clearSessionDraft(submittedScope)
        }
      })
      .catch(err => {
        const restore = rejected()
        submitTrace('composer.result', {
          traceId,
          accepted: false,
          restoredDraft: !displayKind,
          ...(restore ? { restore } : {}),
          threw: String((err as Error | undefined)?.message ?? err).slice(0, 200)
        })
      })
  }

  // External "submit this prompt" requests (e.g. the review pane's agent-ship
  // button) route through the same send path. Match both the composer target
  // and the exact visible surface captured at click time — every tile stays
  // mounted, and a session can be rendered in more than one pane.
  //
  // Busy: a request from a card the user just clicked must not be dropped
  // because the agent is mid-sentence — that gap is exactly when they click.
  // Steer the live turn (the same stop-and-correct a typed message gets), and
  // if the turn has already ended, or a steer is not possible, queue it so it
  // runs next. This holds for hidden setup notes and for visible messages a
  // button sends on the user's behalf alike.
  const externalSubmitRef = useRef({ busy, compacting, dispatchSubmit, onSteer, onSteerHidden })
  externalSubmitRef.current = { busy, compacting, dispatchSubmit, onSteer, onSteerHidden }

  useLayoutEffect(
    () =>
      onComposerSubmitRequest(({ surfaceId: requestedSurfaceId, target, text, displayKind }) => {
        if (
          target === scope.target &&
          surfaceId !== null &&
          requestedSurfaceId === surfaceId &&
          paneVisible &&
          !inputDisabled
        ) {
          const current = externalSubmitRef.current
          const traceId = nextSubmitTraceId()
          submitTrace('composer.enter', { traceId, source: 'external-request', sessionId, chars: text.length })

          // Route + outcome records keep a busy external request correlated end to end (review: Codex).
          const route = (to: string) => submitTrace('composer.route', { traceId, route: to })

          const steerResult = (accepted: boolean, err?: unknown) =>
            submitTrace('steer.result', {
              traceId,
              accepted,
              requeued: !accepted,
              ...(err === undefined ? {} : { threw: String((err as Error | undefined)?.message ?? err).slice(0, 200) })
            })

          if (!current.busy) {
            route('send')
            current.dispatchSubmit(text, undefined, displayKind, traceId)

            return
          }

          const queueKey = activeQueueSessionKeyRef.current

          // External requests contain only text; the unsent draft and its attachments stay in the composer.
          const enqueue = () =>
            void enqueueQueuedPrompt(queueKey, { text, attachments: [], ...(displayKind ? { displayKind } : {}) })

          const steerOrQueue = (steer: (text: string) => unknown) =>
            void Promise.resolve(steer(text))
              .then(accepted => {
                steerResult(Boolean(accepted))

                if (!accepted) {
                  enqueue()
                }
              })
              .catch(err => {
                steerResult(false, err)
                enqueue()
              })

          // A hidden note never becomes a user turn: it rides session.steer into
          // the model's next tool result, and keeps its kind if it has to queue.
          if (displayKind) {
            if (current.onSteerHidden) {
              route('steer-hidden')
              steerOrQueue(current.onSteerHidden)
            } else {
              route('queue')
              enqueue()
            }

            return
          }

          if (
            current.onSteer &&
            !current.compacting &&
            !hasBlockingPromptRequest(sessionId) &&
            text.trim() &&
            !SLASH_COMMAND_RE.test(text.trim())
          ) {
            route('steer-live-turn')
            steerOrQueue(current.onSteer)
          } else {
            route('queue')
            enqueue()
          }
        }
      }),
    [activeQueueSessionKeyRef, inputDisabled, paneVisible, scope.target, sessionId, surfaceId]
  )

  const submitDraft = () => {
    // Unconditional entry trace, BEFORE any guard or session resolution — the
    // only record of a submit that is lost before reaching the gateway.
    const traceId = nextSubmitTraceId()
    const entryEditor = editorRef.current

    submitTrace('composer.enter', {
      traceId,
      source: 'composer',
      sessionId: sessionId ?? null,
      queueKey: activeQueueSessionKeyRef.current ?? null,
      chars: (entryEditor ? composerPlainText(entryEditor) : draftRef.current).length,
      attachments: attachments.length,
      busy,
      disabled,
      compacting,
      queueEdit: Boolean(queueEdit),
      queued: queuedPrompts.length
    })

    const route = (to: string) => submitTrace('composer.route', { traceId, route: to })

    if (disabled) {
      route('abandoned:composer-disabled')

      return
    }

    // Source the text from the DOM editor, not React state. The AUI composer
    // state (`draft`) and the derived `hasComposerPayload` lag the DOM by a
    // render, so on fast typing or IME composition the final keystroke(s) may
    // not have synced yet — reading state here drops the message (Enter looks
    // like it does nothing; typing a trailing space only "fixes" it because the
    // extra input event forces a state sync). draftRef is updated on every
    // input event; refresh it from the editor once more to also cover an
    // in-flight keystroke that hasn't fired its input event yet.
    const editor = editorRef.current

    if (editor) {
      const domText = composerPlainText(editor)

      if (domText !== draftRef.current) {
        draftRef.current = domText
        setComposerText(domText)
      }
    }

    // A path that never got its committing space (`@apps/desktop/` left by a Tab
    // descend, then Enter) is still the reference the user picked — promote it
    // on the way out so it attaches instead of submitting as inert text.
    const text = pathifyRefs(draftRef.current)
    const payloadPresent = text.trim().length > 0 || attachments.length > 0

    // A clarify card parked on this session owns the turn: the agent is blocked
    // inside its tool batch waiting on `clarify.respond`, so a follow-up routed
    // through steer/queue sits undelivered until the clarify's own timeout
    // (default 5 min) — the message looks sent and nothing happens. Typing a
    // real message instead of picking an option IS the answer "none of these":
    // skip the question so the tool returns, then route the words normally.
    //
    // Fire-and-forget, not awaited: the skip clears the card synchronously and
    // both RPCs ride the same socket in call order, so the gateway resolves the
    // clarify before it sees the follow-up. Awaiting first would leave the draft
    // live for a tick — long enough for a second Enter to send it twice.
    if (payloadPresent && !queueEdit && hasClarifyRequest(sessionId)) {
      void skipClarifyRequest(sessionId)
    }

    // Same for a pending connection card: typing declines every target.
    if (payloadPresent && !queueEdit && hasConnectionRequest(sessionId)) {
      void skipConnectionRequest(sessionId)
    }

    // Approval / sudo / secret prompts also park the turn inside a tool batch,
    // but typing CANNOT answer them (no message text approves a command or
    // supplies a password), so there is no skip-and-steer path: a steer would
    // sit undelivered behind the blocked prompt, and stopping the turn to force
    // it through resolves the prompt to empty and ends the turn as "Operation
    // interrupted." — the message looks eaten. Queue the words as the next turn
    // instead; the prompt stays answerable and the queue drains on settle.
    const blockingPrompt = !queueEdit && hasBlockingPromptRequest(sessionId)

    if (queueEdit) {
      route('queue-edit-save')
      exitQueuedEdit('save')
    } else if (busy) {
      // Slash commands should execute immediately even while the agent is
      // busy — they're client-side operations (/yolo, /skin, /new, /help,
      // etc.) or self-contained gateway RPCs (/status, /compress).  onSubmit
      // routes them to executeSlashCommand, which has its own per-command
      // busy guard for commands that genuinely need an idle session (skill
      // /send directives).  Queuing them would make every slash command wait
      // for the current turn to finish, which is how the TUI never behaves.
      if (!attachments.length && SLASH_COMMAND_RE.test(text.trim())) {
        route('slash-while-busy')
        triggerHaptic('submit')
        clearDraft()
        dispatchSubmit(text, undefined, undefined, traceId)
      } else if (!compacting && !blockingPrompt && !attachments.length && text.trim()) {
        // Cursor-style stop-and-correct: interrupt the live turn and redirect
        // it with this text. redirect() preserves the shown reasoning/work; if
        // the turn already ended, steerDraft re-queues so nothing is lost.
        route('steer-live-turn')
        steerDraft(traceId)
      } else if (payloadPresent) {
        // Attachments can't ride a redirect (no tool-result image carriage) —
        // queue the whole payload for the next turn. Same for a turn parked on
        // an approval/sudo/secret prompt: a steer can't reach the model while
        // the tool batch is blocked, so the message runs as the next turn.
        route(compacting ? 'queued:compacting' : blockingPrompt ? 'queued:blocking-prompt' : 'queued:attachments')
        queueCurrentDraft()
      } else {
        route('stop-button')
        // Stop button (the only way to reach here while busy with an empty
        // composer — empty Enter is short-circuited in the keydown handler).
        triggerHaptic('cancel')
        void Promise.resolve(onCancel())
      }
    } else if (!payloadPresent && queuedPrompts.length > 0) {
      route('drain-queued')
      void drainNextQueued()
    } else if (payloadPresent) {
      route('send')
      const submittedAttachments = cloneAttachments(attachments)
      triggerHaptic('submit')
      resetBrowseState(sessionId)
      clearDraft()
      scope.attachments.clear()
      dispatchSubmit(text, submittedAttachments, undefined, traceId)
    } else {
      route('abandoned:empty-payload')
    }

    focusInput()
  }

  // Redirect the live turn with a correction. The gateway either restarts the
  // active model request with its displayed context or waits for the current
  // tool boundary. If the turn already ended, queue the words instead — or, with
  // no queue key to hold them, put them back in the composer.
  const steerDraft = (traceId: string = nextSubmitTraceId()) => {
    const text = draftRef.current.trim()

    // Guard on live editor state, not the render-lagged `canSteer`: a redirect
    // fired on a fast Enter must not be dropped because state hasn't synced.
    if (!onSteer || !text || attachments.length > 0 || SLASH_COMMAND_RE.test(text)) {
      submitTrace('steer.result', { traceId, abandoned: onSteer ? 'not-steerable' : 'no-steer-handler' })

      return
    }

    // Captured at dispatch, like dispatchSubmit; restoreUnsent never repaints another session.
    const steeredScope = activeQueueSessionKeyRef.current
    const steeredChat = newChatRef.current

    triggerHaptic('submit')
    clearDraft()

    // A synchronous throw from onSteer lands in the rejection handler like an asynchronous one.
    void new Promise<boolean>(resolve => resolve(onSteer(text))).then(
      accepted => {
        const requeued = Boolean(!accepted && activeQueueSessionKey)
        // Refused with no queue key: the words go back, without overwriting newer input.
        const restore =
          !accepted && !activeQueueSessionKey
            ? restoreUnsent(steeredScope, steeredChat, { attachments: [], text })
            : undefined
        submitTrace('steer.result', {
          traceId,
          accepted: Boolean(accepted),
          requeued,
          ...(restore ? { restoredDraft: true, restore } : {})
        })

        if (requeued && activeQueueSessionKey) {
          enqueueQueuedPrompt(activeQueueSessionKey, { text, attachments: [] })
        }
      },
      err => {
        // A thrown steer used to be an unhandled rejection that dropped the
        // words; keep them like a refused steer (queue, else restore).
        const restore = activeQueueSessionKey
          ? undefined
          : restoreUnsent(steeredScope, steeredChat, { attachments: [], text })
        submitTrace('steer.result', {
          traceId,
          accepted: false,
          requeued: Boolean(activeQueueSessionKey),
          ...(restore ? { restoredDraft: true, restore } : {}),
          threw: String((err as Error | undefined)?.message ?? err).slice(0, 200)
        })

        if (activeQueueSessionKey) {
          enqueueQueuedPrompt(activeQueueSessionKey, { text, attachments: [] })
        }
      }
    )
  }

  const queueDraft = () => {
    if (disabled || !busy) {
      return
    }

    queueCurrentDraft()
    focusInput()
  }

  return { dispatchSubmit, queueDraft, steerDraft, submitDraft }
}
