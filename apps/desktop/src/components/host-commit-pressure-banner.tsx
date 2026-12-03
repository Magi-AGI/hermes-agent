import { useEffect } from 'react'

import type { DesktopHostCommitPressure } from '@/global'
import { translateNow } from '@/i18n'
import {
  $notifications,
  dismissNotification,
  type NotificationKind,
  type NotificationPlacement,
  notify
} from '@/store/notifications'

// S5 host commit-pressure awareness (HERMES-HANDOFF-2026-11-23 §S5). Main reads the Windows commit charge
// (electron/host-commit-pressure.ts) and pushes its state; this turns it into notices on the shared notification
// stack, following RemoteDisplayBanner: non-modal, no focus steal, and no action button. The restart recommendation
// names the existing "Restart backend" command; nothing here restarts, kills or opens anything.

export const HOST_COMMIT_NOTICE_ID = 'host-commit-pressure'
export const HOST_COMMIT_UNAVAILABLE_NOTICE_ID = 'host-commit-pressure-unavailable'

/** Reads in a row that must fail (with no pressure showing) before saying the monitoring is unavailable: about
 *  1.5 min at main's idle cadence, so one slow PowerShell start is not reported. */
const UNAVAILABLE_NOTICE_AFTER = 3

type Level = DesktopHostCommitPressure['level']

const RANK: Record<Level, number> = { normal: 0, warning: 1, 'restart-recommended': 2 }

interface NoticeContent {
  kind: NotificationKind
  placement: NotificationPlacement
  title: string
  message: string
  detail?: string
}

const t = (key: string, ...args: unknown[]) => translateNow(`hostCommitPressure.${key}`, ...args)
const percentText = (percent: number) => `${percent.toFixed(1)}%`
const gbText = (bytes: number) => `${(bytes / 1024 ** 3).toFixed(1)} GB`

/** The pressure banner for a state, or null when none is due. */
export function hostCommitPressureNotice(state: DesktopHostCommitPressure): NoticeContent | null {
  if (!state.supported || state.level === 'normal') {
    return null
  }

  const { consumers, lastOk, reading } = state

  const lines = [
    reading.status === 'ok'
      ? t('reading', percentText(reading.percent), gbText(reading.committedBytes), gbText(reading.limitBytes))
      : t(
          'readingUnavailable',
          reading.status === 'unavailable' ? reading.reason : t('notReadYet'),
          lastOk ? percentText(lastOk.percent) : null
        )
  ]

  if (state.level === 'restart-recommended') {
    lines.push(t('restartAdvice', translateNow('settings.model.restartBackend')))
  }

  const detail =
    consumers.status === 'ok' && consumers.top.length > 0
      ? t(
          'consumers',
          consumers.top
            .map(consumer => t('consumer', consumer.name, gbText(consumer.privateCommitBytes), consumer.processCount))
            .join(', ')
        )
      : t('consumersUnavailable', consumers.status === 'unavailable' ? consumers.reason : t('notReadYet'))

  return {
    kind: 'warning',
    placement: 'default',
    title: t(state.level === 'restart-recommended' ? 'restartTitle' : 'warningTitle'),
    message: lines.join(' '),
    detail
  }
}

/** The quiet "monitoring unavailable" notice: only while no pressure is known and reads keep failing. */
export function hostCommitUnavailableNotice(state: DesktopHostCommitPressure): NoticeContent | null {
  if (
    !state.supported ||
    state.level !== 'normal' ||
    state.reading.status !== 'unavailable' ||
    state.consecutiveUnavailable < UNAVAILABLE_NOTICE_AFTER
  ) {
    return null
  }

  return {
    kind: 'info',
    placement: 'bottom-right',
    title: t('monitorUnavailableTitle'),
    message: t('monitorUnavailable', state.reading.reason)
  }
}

/**
 * Keeps this window's notices in step with main's state. A state older than one already applied is dropped.
 *
 * Dismissal: a dismissed banner stays hidden until the level rises above the level it was dismissed at. When the
 * level falls, the dismissal falls with it (dismissed at restart-recommended, then back to warning: still hidden, and a
 * later re-escalation shows again). It is forgotten when the episode ends (normal). The monitoring notice stays
 * dismissed until a reading succeeds.
 *
 * Ordering: notify() puts a notice in front of the stack. That is right for a new banner or a level change. A routine
 * update (a new percentage, new sizes) only refreshes a banner that is already in front; behind newer notifications it
 * waits, so the pressure banner never buries them every poll.
 */
export function createHostCommitPressureNotices() {
  let lastSeq = -1
  let level: Level = 'normal'
  let dismissedAt: Level | null = null
  let shownPressure: string | null = null
  let shownLevel: Level | null = null
  let shownUnavailable: string | null = null
  let unavailableDismissed = false
  let disposed = false

  const hidePressure = () => {
    if (shownPressure !== null) {
      // Cleared before dismissing, so onDismiss can tell this from the user's own dismissal.
      shownPressure = null
      shownLevel = null
      dismissNotification(HOST_COMMIT_NOTICE_ID)
    }
  }

  /** May this update call notify() (which brings the banner to the front)? */
  const mayNotifyPressure = (nextLevel: Level) => {
    if (shownPressure === null || nextLevel !== shownLevel) {
      return true
    }

    // -1: gone from the stack some other way, so show it again; 0: already in front, so nothing is buried.
    return $notifications.get().findIndex(item => item.id === HOST_COMMIT_NOTICE_ID) <= 0
  }

  const hideUnavailable = () => {
    if (shownUnavailable !== null) {
      shownUnavailable = null
      dismissNotification(HOST_COMMIT_UNAVAILABLE_NOTICE_ID)
    }
  }

  const apply = (state: DesktopHostCommitPressure | null | undefined) => {
    if (disposed || !state || typeof state.seq !== 'number' || state.seq < lastSeq) {
      return
    }

    lastSeq = state.seq

    if (dismissedAt !== null && RANK[state.level] < RANK[dismissedAt]) {
      dismissedAt = state.level === 'normal' ? null : state.level
    }

    level = state.level

    const pressure = hostCommitPressureNotice(state)

    if (pressure && (dismissedAt === null || RANK[level] > RANK[dismissedAt])) {
      const key = JSON.stringify(pressure)

      if (key !== shownPressure && mayNotifyPressure(level)) {
        shownPressure = key
        shownLevel = level
        notify({
          id: HOST_COMMIT_NOTICE_ID,
          ...pressure,
          durationMs: 0,
          onDismiss: () => {
            if (shownPressure !== null) {
              shownPressure = null
              shownLevel = null
              dismissedAt = level
            }
          }
        })
      }
    } else {
      hidePressure()
    }

    const unavailable = hostCommitUnavailableNotice(state)

    if (!unavailable) {
      unavailableDismissed = false
      hideUnavailable()
    } else if (!unavailableDismissed) {
      const key = JSON.stringify(unavailable)

      if (key !== shownUnavailable) {
        shownUnavailable = key
        notify({
          id: HOST_COMMIT_UNAVAILABLE_NOTICE_ID,
          ...unavailable,
          durationMs: 0,
          onDismiss: () => {
            if (shownUnavailable !== null) {
              shownUnavailable = null
              unavailableDismissed = true
            }
          }
        })
      }
    }
  }

  const dispose = () => {
    disposed = true
    hidePressure()
    hideUnavailable()
  }

  return { apply, dispose }
}

export function HostCommitPressureBanner() {
  useEffect(() => {
    const desktop = window.hermesDesktop

    // An older preload (mid-upgrade) has no S5 bridge: nothing to show.
    if (!desktop?.getHostCommitPressure || !desktop.onHostCommitPressure) {
      return undefined
    }

    const notices = createHostCommitPressureNotices()
    // Subscribe first, then ask for the current state; the seq guard drops whichever of the two is older.
    const unsubscribe = desktop.onHostCommitPressure(notices.apply)

    void desktop.getHostCommitPressure().then(notices.apply, () => undefined)

    return () => {
      unsubscribe()
      notices.dispose()
    }
  }, [])

  return null
}
