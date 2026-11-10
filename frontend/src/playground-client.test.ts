import { afterEach, describe, expect, it, vi } from 'vitest'
import { playgroundApi } from './playground-client'

describe('playground API client', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('uses the ID token for Platform and the access token for AgentCore streams', async () => {
    vi.stubGlobal('sessionStorage', {
      getItem: (key: string) => key === 'aurinara.platform.agent_access_token'
        ? 'agent-access-token'
        : 'id-token',
    })
    const fetch = vi.fn().mockResolvedValue(new Response(
      'event: completed\ndata: {"status":"completed"}\n\n',
      { status: 200, headers: { 'Content-Type': 'text/event-stream' } },
    ))
    vi.stubGlobal('fetch', fetch)

    const events: object[] = []
    await playgroundApi.message(
      'conversation-1',
      'hello',
      new AbortController().signal,
      (event) => events.push(event),
    )

    expect(fetch).toHaveBeenCalledWith(
      '/v1/playground/conversations/conversation-1/messages',
      expect.objectContaining({
        headers: expect.objectContaining({
          Authorization: 'Bearer id-token',
          'X-AgentCore-Access-Token': 'agent-access-token',
        }),
      }),
    )
    expect(events).toEqual([{ type: 'completed', status: 'completed' }])
  })

  it('uses DELETE for conversations and revision-guarded agent removal', async () => {
    vi.stubGlobal('sessionStorage', { getItem: () => 'id-token' })
    const fetch = vi.fn().mockResolvedValue(new Response(null, { status: 204 }))
    vi.stubGlobal('fetch', fetch)

    await playgroundApi.deleteConversation('conversation-1')
    await playgroundApi.deleteAgent({ id: 'agent-1', revision: 3 } as Parameters<typeof playgroundApi.deleteAgent>[0])

    expect(fetch).toHaveBeenNthCalledWith(1, '/v1/playground/conversations/conversation-1', expect.objectContaining({ method: 'DELETE' }))
    expect(fetch).toHaveBeenNthCalledWith(2, '/v1/playground/admin/agents/agent-1', expect.objectContaining({
      method: 'DELETE',
      headers: expect.objectContaining({ 'If-Match': '"3"' }),
    }))
  })
})
