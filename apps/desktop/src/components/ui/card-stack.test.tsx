import { act, cleanup, fireEvent, render, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { deferred } from '@/test/deferred'
import { stubResizeObserver } from '@/test/jsdom'

import { CardStack } from './card-stack'

function Stack({ items }: { items: string[] }) {
  return (
    <CardStack getKey={item => item} items={items} surfaceClassName="border">
      {(item, action) => <button disabled={!action.active || action.busy}>{item}</button>}
    </CardStack>
  )
}

beforeEach(() => {
  stubResizeObserver()
  vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockReturnValue(96)
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('CardStack completion footprint', () => {
  it('retires the footprint while the final card departs, not after it disappears', () => {
    const { container, rerender } = render(<Stack items={['first']} />)
    const host = container.querySelector<HTMLElement>('[data-slot="card-stack"]')!
    expect(parseFloat(host.style.minHeight)).toBeGreaterThan(0)

    rerender(<Stack items={[]} />)

    // The painted exit can continue, but it cannot leave its full layout
    // height behind until the last frame and make a bottom-locked chat snap.
    expect(host.querySelector('[data-stack-key]')).not.toBeNull()
    expect(host.querySelector('[data-stack-key]')?.hasAttribute('inert')).toBe(true)
    expect(host.style.minHeight).toBe('0px')
    expect(host.style.transition).toContain('min-height')
  })

  it('keeps the next live card measured when a previous departure finishes', async () => {
    const { container, rerender, getByRole } = render(<Stack items={['first']} />)
    const host = container.querySelector<HTMLElement>('[data-slot="card-stack"]')!
    const occupiedHeight = host.style.minHeight
    rerender(<Stack items={[]} />)
    rerender(<Stack items={['next']} />)

    await waitFor(() => expect(container.querySelector('[data-stack-key="first"]')).toBeNull())

    expect(container.querySelector('[data-slot="card-stack"]')).toBe(host)
    expect((getByRole('button', { name: 'next' }) as HTMLButtonElement).disabled).toBe(false)
    expect(host.style.minHeight).toBe(occupiedHeight)
    expect(host.style.transition).toBe('')
  })
})

function DepartingStack({ items, onCommit }: { items: string[]; onCommit: (item: string) => void }) {
  return (
    <CardStack getKey={item => item} items={items} surfaceClassName="border">
      {(item, action) => (
        <button disabled={!action.active || action.busy} onClick={() => void action.depart(() => onCommit(item))}>
          {item}
        </button>
      )}
    </CardStack>
  )
}

// An async commit, as an approval's reply is. The button has no `disabled`, so
// only the departure latch can refuse a second press.
function AsyncDepartingStack({ items, onCommit }: { items: string[]; onCommit: (item: string) => Promise<void> }) {
  return (
    <CardStack getKey={item => item} items={items} surfaceClassName="border">
      {(item, action) => (
        <button onClick={() => void action.depart(() => onCommit(item)).catch(() => undefined)}>{item}</button>
      )}
    </CardStack>
  )
}

describe('CardStack departure latch', () => {
  it('makes a card live again when its key comes back while it departs', () => {
    const commits: string[] = []
    const commit = (item: string) => void commits.push(item)
    const { container, getByRole, rerender } = render(<DepartingStack items={['notice']} onCommit={commit} />)

    fireEvent.click(getByRole('button', { name: 'notice' }))
    // The consumer drops the item, as a dismissed toast does, and the card
    // starts its exit.
    rerender(<DepartingStack items={[]} onCommit={commit} />)

    const card = container.querySelector<HTMLElement>('[data-stack-key="notice"]')!

    expect(card.hasAttribute('inert')).toBe(true)

    // The same key comes back before the exit ends, as a re-notified toast does.
    rerender(<DepartingStack items={['notice']} onCommit={commit} />)

    expect(container.querySelector('[data-stack-key="notice"]')).toBe(card)
    expect.soft(card.getAttribute('data-stack-busy')).toBe('false')
    expect.soft(card.hasAttribute('inert')).toBe(false)
    expect.soft((getByRole('button', { name: 'notice' }) as HTMLButtonElement).disabled).toBe(false)

    fireEvent.click(getByRole('button', { name: 'notice' }))

    expect(commits).toEqual(['notice', 'notice'])
  })

  it('still lets a departed card leave for good when its key does not come back', async () => {
    const commit = vi.fn()
    const { container, getByRole, rerender } = render(<DepartingStack items={['notice']} onCommit={commit} />)

    fireEvent.click(getByRole('button', { name: 'notice' }))
    rerender(<DepartingStack items={[]} onCommit={commit} />)

    await waitFor(() => expect(container.querySelector('[data-stack-key="notice"]')).toBeNull())
    expect(commit).toHaveBeenCalledTimes(1)
  })

  it('still ignores a second press on a live card while the first commit is in flight', async () => {
    const reply = deferred()
    let commits = 0

    const { getByRole } = render(
      <CardStack getKey={item => item} items={['live']} surfaceClassName="border">
        {(item, action) => (
          <button
            onClick={() =>
              void action.depart(() => {
                commits += 1

                return reply.promise
              })
            }
          >
            {item}
          </button>
        )}
      </CardStack>
    )

    fireEvent.click(getByRole('button', { name: 'live' }))
    fireEvent.click(getByRole('button', { hidden: true, name: 'live' }))

    expect(commits).toBe(1)

    await act(async () => {
      reply.resolve()
      await reply.promise
    })
  })

  // A commit that has not settled (an approval waiting on its reply) keeps the
  // card latched even if the consumer shows its key again meanwhile, so a
  // second press cannot start a second commit. Once that commit settles with
  // the card still shown, the card is live again.
  it('keeps a card latched while its commit is still running, even when its key comes back meanwhile', async () => {
    const reply = deferred()
    const commits: string[] = []

    const commit = (item: string) => {
      commits.push(item)

      return reply.promise
    }

    const { container, getByRole, rerender } = render(<AsyncDepartingStack items={['live']} onCommit={commit} />)

    fireEvent.click(getByRole('button', { name: 'live' }))
    rerender(<AsyncDepartingStack items={[]} onCommit={commit} />)

    const card = container.querySelector<HTMLElement>('[data-stack-key="live"]')!

    rerender(<AsyncDepartingStack items={['live']} onCommit={commit} />)

    expect(container.querySelector('[data-stack-key="live"]')).toBe(card)
    expect.soft(card.getAttribute('data-stack-busy')).toBe('true')
    expect.soft(card.hasAttribute('inert')).toBe(true)

    fireEvent.click(getByRole('button', { hidden: true, name: 'live' }))

    expect(commits).toEqual(['live'])

    await act(async () => {
      reply.resolve()
      await reply.promise
    })

    await waitFor(() => expect(card.getAttribute('data-stack-busy')).toBe('false'))
    expect(card.hasAttribute('inert')).toBe(false)

    fireEvent.click(getByRole('button', { name: 'live' }))

    expect(commits).toEqual(['live', 'live'])
  })

  it('still lets a card leave when it came back mid-commit and the commit then takes it away', async () => {
    const reply = deferred()
    const commit = vi.fn(() => reply.promise)
    const { container, getByRole, rerender } = render(<AsyncDepartingStack items={['live']} onCommit={commit} />)

    fireEvent.click(getByRole('button', { name: 'live' }))
    rerender(<AsyncDepartingStack items={[]} onCommit={commit} />)
    rerender(<AsyncDepartingStack items={['live']} onCommit={commit} />)

    const card = container.querySelector<HTMLElement>('[data-stack-key="live"]')!

    // The commit removes the item as it settles, as an approval reply does.
    rerender(<AsyncDepartingStack items={[]} onCommit={commit} />)

    await act(async () => {
      reply.resolve()
      await reply.promise
    })

    expect(card.hasAttribute('inert')).toBe(true)
    await waitFor(() => expect(container.querySelector('[data-stack-key="live"]')).toBeNull())
    expect(commit).toHaveBeenCalledTimes(1)
  })

  it('still returns a card that came back mid-commit when that commit fails', async () => {
    const reply = deferred()
    let commits = 0

    const commit = () => {
      commits += 1

      return reply.promise
    }

    const { container, getByRole, rerender } = render(<AsyncDepartingStack items={['live']} onCommit={commit} />)

    fireEvent.click(getByRole('button', { name: 'live' }))
    rerender(<AsyncDepartingStack items={[]} onCommit={commit} />)
    rerender(<AsyncDepartingStack items={['live']} onCommit={commit} />)

    await act(async () => {
      reply.reject(new Error('reply failed'))
      await reply.promise.catch(() => undefined)
    })

    const card = container.querySelector<HTMLElement>('[data-stack-key="live"]')!

    await waitFor(() => expect(card.getAttribute('data-stack-busy')).toBe('false'))
    expect(card.hasAttribute('inert')).toBe(false)

    await act(async () => {
      fireEvent.click(getByRole('button', { name: 'live' }))
    })

    expect(commits).toBe(2)
  })
})
