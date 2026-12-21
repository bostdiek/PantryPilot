import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest';

import { ApiErrorImpl } from '../../types/api';
import type {
  ChatStreamCallbacks,
  ConversationSummary,
} from '../../types/Chat';
import { takePendingChatRecovery } from '../../utils/sessionRecovery';
import { useAuthStore } from '../useAuthStore';
import { useChatStore } from '../useChatStore';

// Mock the chat API endpoints
vi.mock('../../api/endpoints/chat', () => ({
  fetchConversations: vi.fn(),
  fetchMessages: vi.fn(),
  resumeRecipeConversation: vi.fn(),
  createRecipeConversation: vi.fn(),
  selectRecipeConversation: vi.fn(),
  streamChatMessage: vi.fn(),
  acceptAction: vi.fn(),
  cancelAction: vi.fn(),
  deleteConversation: vi.fn(),
}));

// Mock logger to avoid console noise
vi.mock('../../lib/logger', () => ({
  logger: {
    debug: vi.fn(),
    error: vi.fn(),
  },
}));
vi.mock('../../lib/telemetry', () => ({
  createProductTelemetryRequestMetadata: vi.fn((input) => ({
    requestId: 'store-req-id',
    featureName: input.featureName,
    conversationId: input.conversationId,
  })),
  emitProductTelemetryEvent: vi.fn(),
  getTelemetryLatencyMs: vi.fn(() => 10),
  classifyTelemetryError: vi.fn(() => 'mock_error'),
}));

// Get the mocked functions
const getMocks = async () => {
  const chatApi = await import('../../api/endpoints/chat');
  return {
    fetchConversations: chatApi.fetchConversations as ReturnType<typeof vi.fn>,
    fetchMessages: chatApi.fetchMessages as ReturnType<typeof vi.fn>,
    resumeRecipeConversation: chatApi.resumeRecipeConversation as ReturnType<
      typeof vi.fn
    >,
    createRecipeConversation: chatApi.createRecipeConversation as ReturnType<
      typeof vi.fn
    >,
    selectRecipeConversation: chatApi.selectRecipeConversation as ReturnType<
      typeof vi.fn
    >,
    streamChatMessage: chatApi.streamChatMessage as ReturnType<typeof vi.fn>,
    acceptAction: chatApi.acceptAction as ReturnType<typeof vi.fn>,
    cancelAction: chatApi.cancelAction as ReturnType<typeof vi.fn>,
    deleteConversation: chatApi.deleteConversation as ReturnType<typeof vi.fn>,
  };
};

describe('useChatStore', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    localStorage.clear();
    sessionStorage.clear();
    useAuthStore.setState({
      token: 'test-token',
      user: { id: 'test-user', username: 'test', email: 'test@example.com' },
      logoutReason: null,
    });

    act(() => {
      useChatStore.setState({
        hasHydrated: true,
        conversations: [],
        activeConversationId: null,
        activeGeneralConversationId: null,
        activeRecipeConversationIds: {},
        confirmedRecipeConversationIds: {},
        messagesByConversationId: {},
        hasPreviousMessagesByConversationId: {},
        oldestServerMessageIdByConversationId: {},
        isLoading: false,
        isStreaming: false,
        streamingMessageId: null,
        streamingConversationId: null,
        pendingHistoryByConversationId: {},
        terminalHistoryByConversationId: {},
        accountId: 'test-user',
        error: null,
        _abortController: null,
      });
    });
  });

  afterEach(() => {
    vi.clearAllTimers();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  test('initializes with empty conversations', () => {
    const { result } = renderHook(() => useChatStore());

    expect(result.current.conversations).toEqual([]);
    expect(result.current.activeConversationId).toBeNull();
    expect(result.current.messagesByConversationId).toEqual({});
  });

  test.each([0, 1])(
    'discards ownerless persisted conversations at version %s',
    async (version) => {
      localStorage.setItem(
        'chat',
        JSON.stringify({
          version,
          state: {
            conversations: [
              {
                id: 'private',
                title: 'Private',
                createdAt: '2026-01-01',
                lastMessageAt: '2026-01-01',
              },
            ],
            messagesByConversationId: {
              private: [{ id: 'secret', content: 'Private' }],
            },
          },
        })
      );
      await useChatStore.persist.rehydrate();
      expect(useChatStore.getState().conversations).toEqual([]);
      expect(useChatStore.getState().messagesByConversationId).toEqual({});
    }
  );

  test('does not send or cache a reply before its owner is verified', async () => {
    const mocks = await getMocks();
    useAuthStore.setState({ user: null });
    await useChatStore.getState().sendMessage('Private');
    expect(mocks.streamChatMessage).not.toHaveBeenCalled();
    expect(useChatStore.getState().messagesByConversationId).toEqual({});
    expect(useChatStore.getState().hasHydrated).toBe(false);
  });

  test('retains a pending prompt for the same account on session expiry', async () => {
    const mocks = await getMocks();
    let finish!: () => void;
    mocks.streamChatMessage.mockImplementation(
      () => new Promise<void>((resolve) => (finish = resolve))
    );
    await useChatStore.getState().createConversation('Chat');
    const request = useChatStore.getState().sendMessage('Recover me');
    useAuthStore.getState().logout('expired');
    expect(takePendingChatRecovery('other-user')).toBeUndefined();
    expect(takePendingChatRecovery('test-user')).toBe('Recover me');
    expect(useChatStore.getState().messagesByConversationId).toEqual({});
    finish();
    await request;
  });

  test('reconciles consecutive terminal turns after local IDs are replaced', async () => {
    const mocks = await getMocks();
    const createdAt = '2026-01-01T00:00:00Z';
    const terminal = (n: number) => ({
      user: {
        id: `local-user-${n}`,
        conversationId: 'c',
        role: 'user' as const,
        content: `prompt ${n}`,
        createdAt,
      },
      assistant: {
        id: `local-reply-${n}`,
        conversationId: 'c',
        role: 'assistant' as const,
        streamError: `failure ${n}`,
        createdAt,
      },
      ...(n === 2 ? { previousMessageId: 'local-reply-1' } : {}),
    });
    useChatStore.setState({
      terminalHistoryByConversationId: { c: [terminal(1), terminal(2)] },
    });
    const server = (id: string, role: 'user' | 'assistant', text: string) => ({
      id,
      role,
      content_blocks: text ? [{ type: 'text', text }] : [],
      created_at: createdAt,
    });
    mocks.fetchMessages.mockResolvedValue({
      messages: [
        server('user-1', 'user', 'prompt 1'),
        server('reply-1', 'assistant', ''),
        server('user-2', 'user', 'prompt 2'),
        server('reply-2', 'assistant', ''),
      ],
      has_more: false,
    });
    await useChatStore.getState().loadMessages('c');
    const messages = useChatStore.getState().messagesByConversationId.c;
    expect(messages.map((message) => message.id)).toEqual([
      'user-1',
      'reply-1',
      'user-2',
      'reply-2',
    ]);
    expect(messages[3].streamError).toBe('failure 2');
  });

  test.each(['error', 'cancel'])(
    'does not attach an earlier unsaved failure to a repeated %s turn',
    async (outcome) => {
      const mocks = await getMocks();
      const createdAt = '2026-01-01T00:00:00Z';
      const firstUser = {
        id: 'local-user',
        conversationId: 'c',
        role: 'user' as const,
        content: 'repeat',
        createdAt,
      };
      const firstReply = {
        id: 'local-reply',
        conversationId: 'c',
        role: 'assistant' as const,
        streamError: 'Offline',
        createdAt,
      };
      useChatStore.setState({
        conversations: [
          { id: 'c', title: 'Chat', createdAt, lastMessageAt: createdAt },
        ],
        activeConversationId: 'c',
        messagesByConversationId: { c: [firstUser, firstReply] },
        terminalHistoryByConversationId: {
          c: [{ user: firstUser, assistant: firstReply }],
        },
      });
      mocks.streamChatMessage.mockImplementation(
        async (_id, _text, callbacks: ChatStreamCallbacks) => {
          callbacks.onDelta?.('Partial retry', 'retry-reply');
          if (outcome === 'error')
            callbacks.onError?.('failed', 'Retry failed');
          else useChatStore.getState().cancelPendingAssistantReply();
        }
      );
      await useChatStore.getState().sendMessage('repeat');
      mocks.fetchMessages.mockResolvedValue({
        messages: [
          {
            id: 'retry-user',
            role: 'user',
            content_blocks: [{ type: 'text', text: 'repeat' }],
            created_at: createdAt,
          },
          {
            id: 'retry-reply',
            role: 'assistant',
            content_blocks: [],
            created_at: createdAt,
          },
        ],
        has_more: false,
      });
      await useChatStore.getState().loadMessages('c');
      const messages = useChatStore.getState().messagesByConversationId.c;
      expect(messages.map((message) => message.id)).toEqual([
        'local-user',
        'local-reply',
        'retry-user',
        'retry-reply',
      ]);
      expect(messages[1].streamError).toBe('Offline');
      expect(messages[3].blocks).toEqual([
        { type: 'text', text: 'Partial retry' },
      ]);
      if (outcome === 'error')
        expect(messages[3].streamError).toBe('Retry failed');
    }
  );

  test('reconciles an identical retry after a failed reply with a known server ID', async () => {
    const mocks = await getMocks();
    const createdAt = '2026-01-01T00:00:00Z';
    useChatStore.setState({
      conversations: [
        { id: 'c', title: 'Chat', createdAt, lastMessageAt: createdAt },
      ],
      activeConversationId: 'c',
    });
    mocks.streamChatMessage
      .mockImplementationOnce(async (_id, _text, callbacks) => {
        callbacks.onDelta?.('First partial', 'reply-1');
        callbacks.onError?.('failed', 'First failure');
      })
      .mockImplementationOnce(async (_id, _text, callbacks) => {
        callbacks.onError?.('failed', 'Retry failure');
      });
    await useChatStore.getState().sendMessage('repeat');
    await useChatStore.getState().sendMessage('repeat');
    const server = (id: string, role: 'user' | 'assistant') => ({
      id,
      role,
      content_blocks: role === 'user' ? [{ type: 'text', text: 'repeat' }] : [],
      created_at: createdAt,
    });
    mocks.fetchMessages.mockResolvedValue({
      messages: [
        server('user-1', 'user'),
        server('reply-1', 'assistant'),
        server('user-2', 'user'),
        server('reply-2', 'assistant'),
      ],
      has_more: false,
    });
    await useChatStore.getState().loadMessages('c');
    const messages = useChatStore.getState().messagesByConversationId.c;
    expect(messages.map((message) => message.id)).toEqual([
      'user-1',
      'reply-1',
      'user-2',
      'reply-2',
    ]);
    expect(messages[1].streamError).toBe('First failure');
    expect(messages[3].streamError).toBe('Retry failure');
  });

  test('requests creation authorization only until the server confirms the chat', async () => {
    const mocks = await getMocks();
    mocks.streamChatMessage.mockImplementation(
      async (_id, _text, callbacks: ChatStreamCallbacks) => {
        callbacks.onDelta?.('Answer', 'server-reply');
        callbacks.onDone?.();
      }
    );
    await useChatStore.getState().createConversation('Chat');
    await useChatStore.getState().sendMessage('First');
    await useChatStore.getState().sendMessage('Second');
    expect(mocks.streamChatMessage.mock.calls[0][6]).toBe(true);
    expect(mocks.streamChatMessage.mock.calls[1][6]).toBe(false);
  });

  test.each(['status', 'error'])(
    'retains a failed paginated reply identified by its %s event',
    async (source) => {
      vi.setSystemTime(new Date('2026-01-01T00:00:00Z'));
      const mocks = await getMocks();
      mocks.streamChatMessage.mockImplementation(
        async (_id, _text, callbacks: ChatStreamCallbacks) => {
          if (source === 'status') {
            callbacks.onStatus?.('thinking', undefined, 'saved-reply');
            callbacks.onError?.('failed', 'Assistant failed');
          } else {
            callbacks.onError?.('failed', 'Assistant failed', 'saved-reply');
          }
        }
      );
      await useChatStore.getState().createConversation('Chat');
      const conversationId = useChatStore.getState().activeConversationId!;
      await useChatStore.getState().sendMessage('Hello');
      mocks.fetchMessages.mockResolvedValue({
        messages: [
          {
            id: 'saved-user',
            role: 'user',
            content_blocks: [{ type: 'text', text: 'Hello' }],
            created_at: '2026-01-01T00:00:01Z',
          },
          {
            id: 'saved-reply',
            role: 'assistant',
            content_blocks: [],
            created_at: '2026-01-01T00:00:02Z',
          },
        ],
        has_more: true,
      });
      await useChatStore.getState().loadMessages(conversationId);
      const messages =
        useChatStore.getState().messagesByConversationId[conversationId];
      expect(messages.map((message) => message.id)).toEqual([
        'saved-user',
        'saved-reply',
      ]);
      expect(messages[1].streamError).toBe('Assistant failed');
    }
  );

  test('keeps indistinguishable failed retries as separate local turns', async () => {
    const mocks = await getMocks();
    const createdAt = '2026-01-01T00:00:00Z';
    const firstUser = {
      id: 'local-user',
      conversationId: 'c',
      role: 'user' as const,
      content: 'repeat',
      createdAt,
    };
    const firstReply = {
      id: 'local-reply',
      conversationId: 'c',
      role: 'assistant' as const,
      streamError: 'Offline',
      createdAt,
    };
    useChatStore.setState({
      conversations: [
        { id: 'c', title: 'Chat', createdAt, lastMessageAt: createdAt },
      ],
      activeConversationId: 'c',
      messagesByConversationId: { c: [firstUser, firstReply] },
      terminalHistoryByConversationId: {
        c: [{ user: firstUser, assistant: firstReply }],
      },
    });
    mocks.streamChatMessage.mockImplementation(
      async (_id, _text, callbacks: ChatStreamCallbacks) => {
        callbacks.onError?.('failed', 'Retry failed');
      }
    );
    await useChatStore.getState().sendMessage('repeat');
    mocks.fetchMessages.mockResolvedValue({
      messages: [
        {
          id: 'saved-user',
          role: 'user',
          content_blocks: [{ type: 'text', text: 'repeat' }],
          created_at: createdAt,
        },
        {
          id: 'saved-reply',
          role: 'assistant',
          content_blocks: [],
          created_at: createdAt,
        },
      ],
      has_more: false,
    });
    await useChatStore.getState().loadMessages('c');
    const messages = useChatStore.getState().messagesByConversationId.c;
    expect(
      messages.find((message) => message.id === 'saved-reply')?.streamError
    ).toBeUndefined();
    expect(
      messages
        .filter((message) => message.streamError)
        .map((message) => message.streamError)
    ).toEqual(['Offline', 'Retry failed']);
  });

  test('uses the last server-backed message as an anchor after a local follow-up', async () => {
    const mocks = await getMocks();
    const createdAt = '2026-01-01T00:00:00Z';
    useChatStore.setState({
      conversations: [
        { id: 'c', title: 'Chat', createdAt, lastMessageAt: createdAt },
      ],
      activeConversationId: 'c',
      messagesByConversationId: {
        c: [
          {
            id: 'server-reply',
            conversationId: 'c',
            role: 'assistant',
            createdAt,
          },
        ],
      },
    });
    useChatStore.getState().appendLocalAssistantMessage('Local follow-up');
    mocks.streamChatMessage.mockImplementation(
      async (_id, _text, callbacks: ChatStreamCallbacks) => {
        callbacks.onError?.('failed', 'Failed');
      }
    );
    await useChatStore.getState().sendMessage('Next');
    expect(
      useChatStore.getState().terminalHistoryByConversationId.c[0]
        .previousMessageId
    ).toBe('server-reply');
  });

  test('uses a server cursor and restores terminal overlays when loading older history', async () => {
    const mocks = await getMocks();
    const old = '2026-01-01T00:00:00Z';
    const recent = '2026-01-02T00:00:00Z';
    const user = {
      id: 'local-user',
      conversationId: 'c',
      role: 'user' as const,
      content: 'old',
      createdAt: old,
    };
    const assistant = {
      id: 'local-reply',
      conversationId: 'c',
      role: 'assistant' as const,
      streamError: 'Failed',
      createdAt: old,
    };
    useChatStore.setState({
      terminalHistoryByConversationId: {
        c: [
          {
            user,
            assistant,
            serverUserId: 'server-user',
            serverAssistantId: 'server-reply',
          },
        ],
      },
    });
    mocks.fetchMessages
      .mockResolvedValueOnce({
        messages: [
          {
            id: 'recent',
            role: 'user',
            content_blocks: [{ type: 'text', text: 'recent' }],
            created_at: recent,
          },
        ],
        has_more: true,
      })
      .mockResolvedValueOnce({
        messages: [
          {
            id: 'server-user',
            role: 'user',
            content_blocks: [{ type: 'text', text: 'old' }],
            created_at: old,
          },
          {
            id: 'server-reply',
            role: 'assistant',
            content_blocks: [],
            created_at: old,
          },
        ],
        has_more: false,
      });
    await useChatStore.getState().loadMessages('c');
    expect(
      useChatStore.getState().messagesByConversationId.c.map((m) => m.id)
    ).toEqual(['recent']);
    await useChatStore.getState().loadMoreMessages('c');
    expect(mocks.fetchMessages).toHaveBeenLastCalledWith('c', 200, 'recent');
    expect(
      useChatStore.getState().messagesByConversationId.c[1].streamError
    ).toBe('Failed');
  });

  test('does not duplicate a terminal reply when pagination splits its turn', async () => {
    const mocks = await getMocks();
    const createdAt = '2026-01-01T00:00:00Z';
    const user = {
      id: 'local-user',
      conversationId: 'c',
      role: 'user' as const,
      content: 'old',
      createdAt,
    };
    const assistant = {
      id: 'local-reply',
      conversationId: 'c',
      role: 'assistant' as const,
      streamError: 'Failed',
      createdAt,
    };
    useChatStore.setState({
      terminalHistoryByConversationId: {
        c: [
          {
            user,
            assistant,
            serverUserId: 'server-user',
            serverAssistantId: 'server-reply',
          },
        ],
      },
    });
    mocks.fetchMessages
      .mockResolvedValueOnce({
        messages: [
          {
            id: 'server-reply',
            role: 'assistant',
            content_blocks: [],
            created_at: createdAt,
          },
        ],
        has_more: true,
      })
      .mockResolvedValueOnce({
        messages: [
          {
            id: 'server-user',
            role: 'user',
            content_blocks: [{ type: 'text', text: 'old' }],
            created_at: createdAt,
          },
        ],
        has_more: false,
      });
    await useChatStore.getState().loadMessages('c');
    await useChatStore.getState().loadMoreMessages('c');
    expect(
      useChatStore.getState().messagesByConversationId.c.map((m) => m.id)
    ).toEqual(['server-user', 'server-reply']);
    expect(
      useChatStore.getState().messagesByConversationId.c[1].streamError
    ).toBe('Failed');
  });

  test.each(['latest', 'older'])(
    'restores an unresolved streamed assistant ID in the %s page',
    async (page) => {
      const mocks = await getMocks();
      const old = '2026-01-01T00:00:00Z';
      const recent = '2026-01-02T00:00:00Z';
      const user = {
        id: 'local-user',
        conversationId: 'c',
        role: 'user' as const,
        content: 'old',
        createdAt: old,
      };
      const assistant = {
        id: 'streamed-reply',
        conversationId: 'c',
        role: 'assistant' as const,
        blocks: [{ type: 'text' as const, text: 'Partial' }],
        streamError: 'Failed',
        createdAt: old,
      };
      const reply = {
        id: 'streamed-reply',
        role: 'assistant',
        content_blocks: [],
        created_at: old,
      };
      const newest = {
        id: 'recent',
        role: 'user',
        content_blocks: [{ type: 'text', text: 'recent' }],
        created_at: recent,
      };
      useChatStore.setState({
        terminalHistoryByConversationId: { c: [{ user, assistant }] },
      });
      mocks.fetchMessages.mockResolvedValueOnce({
        messages: page === 'latest' ? [reply, newest] : [newest],
        has_more: true,
      });
      if (page === 'older') {
        mocks.fetchMessages.mockResolvedValueOnce({
          messages: [reply],
          has_more: false,
        });
      }

      await useChatStore.getState().loadMessages('c');
      if (page === 'older') await useChatStore.getState().loadMoreMessages('c');
      const replies = useChatStore
        .getState()
        .messagesByConversationId.c.filter(
          (message) => message.id === reply.id
        );
      expect(replies).toHaveLength(1);
      expect(replies[0]).toMatchObject({
        streamError: 'Failed',
        blocks: [{ type: 'text', text: 'Partial' }],
      });
    }
  );

  test('restores an unsaved older turn using its anchor across multiple pages', async () => {
    const mocks = await getMocks();
    const user = {
      id: 'local-user',
      conversationId: 'c',
      role: 'user' as const,
      content: 'Offline prompt',
      createdAt: '2026-01-02T00:00:00Z',
    };
    const assistant = {
      id: 'local-reply',
      conversationId: 'c',
      role: 'assistant' as const,
      streamError: 'Offline',
      createdAt: user.createdAt,
    };
    const message = (id: string, createdAt: string) => ({
      id,
      role: 'assistant',
      content_blocks: [],
      created_at: createdAt,
    });
    useChatStore.setState({
      terminalHistoryByConversationId: {
        c: [{ user, assistant, previousMessageId: 'anchor' }],
      },
    });
    mocks.fetchMessages
      .mockResolvedValueOnce({
        messages: [message('recent', '2026-01-04T00:00:00Z')],
        has_more: true,
      })
      .mockResolvedValueOnce({
        messages: [message('anchor', '2026-01-01T00:00:00Z')],
        has_more: true,
      })
      .mockResolvedValueOnce({
        messages: [message('older', '2025-12-01T00:00:00Z')],
        has_more: false,
      });

    await useChatStore.getState().loadMessages('c');
    await useChatStore.getState().loadMoreMessages('c');
    await useChatStore.getState().loadMoreMessages('c');
    expect(mocks.fetchMessages).toHaveBeenLastCalledWith('c', 200, 'anchor');
    const messages = useChatStore.getState().messagesByConversationId.c;
    expect(messages.map((message) => message.id)).toEqual([
      'older',
      'anchor',
      'local-user',
      'local-reply',
      'recent',
    ]);
    expect(messages[3].streamError).toBe('Offline');
  });

  test.each(['missing', 'evicted'])(
    'refreshes history before pagination when its server cursor is %s',
    async (cursorState) => {
      const mocks = await getMocks();
      const createdAt = '2026-01-02T00:00:00Z';
      useChatStore.setState({
        messagesByConversationId: {
          c: [{ id: 'local', conversationId: 'c', role: 'user', createdAt }],
        },
        hasPreviousMessagesByConversationId: { c: true },
        oldestServerMessageIdByConversationId:
          cursorState === 'evicted' ? { c: 'evicted-server-id' } : {},
      });
      mocks.fetchMessages
        .mockResolvedValueOnce({
          messages: [
            {
              id: 'server-cursor',
              role: 'user',
              content_blocks: [{ type: 'text', text: 'Recent' }],
              created_at: createdAt,
            },
          ],
          has_more: true,
        })
        .mockResolvedValueOnce({
          messages: [
            {
              id: 'older',
              role: 'user',
              content_blocks: [{ type: 'text', text: 'Older' }],
              created_at: '2026-01-01T00:00:00Z',
            },
          ],
          has_more: false,
        });
      await useChatStore.getState().loadMoreMessages('c');
      expect(mocks.fetchMessages).toHaveBeenNthCalledWith(1, 'c', 200);
      expect(mocks.fetchMessages).toHaveBeenNthCalledWith(
        2,
        'c',
        200,
        'server-cursor'
      );
      expect(
        useChatStore.getState().messagesByConversationId.c.map((m) => m.id)
      ).toEqual(['older', 'server-cursor']);
    }
  );

  test('removes a terminal conversation locally when deletion returns not found', async () => {
    const mocks = await getMocks();
    const createdAt = '2026-01-01T00:00:00Z';
    useChatStore.setState({
      conversations: [
        { id: 'c', title: 'Chat', createdAt, lastMessageAt: createdAt },
      ],
      activeConversationId: 'c',
      activeGeneralConversationId: 'c',
      pendingHistoryByConversationId: { c: null },
    });
    mocks.deleteConversation.mockRejectedValue(
      new ApiErrorImpl('Not found', 404, 'http_error')
    );
    await useChatStore.getState().deleteConversation('c');
    expect(
      useChatStore.getState().conversations.some((c) => c.id === 'c')
    ).toBe(false);
    expect(
      useChatStore.getState().pendingHistoryByConversationId.c
    ).toBeUndefined();
  });

  test('ignores conversation and message responses from a previous login', async () => {
    const mocks = await getMocks();
    let resolveList!: (value: unknown) => void;
    let resolveMessages!: (value: unknown) => void;
    mocks.fetchConversations.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveList = resolve;
        })
    );
    mocks.fetchMessages.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveMessages = resolve;
        })
    );
    const userA = { id: 'a', username: 'a', email: 'a@example.com' };
    const userB = { id: 'b', username: 'b', email: 'b@example.com' };
    useAuthStore.setState({ token: 'a', user: userA });
    const list = useChatStore.getState().loadConversations();
    const history = useChatStore.getState().loadMessages('old');
    useAuthStore.setState({ token: null, user: null });
    useAuthStore.setState({ token: 'b', user: userB });
    resolveList({
      conversations: [
        {
          id: 'old',
          title: 'Private',
          created_at: new Date().toISOString(),
          last_activity_at: new Date().toISOString(),
        },
      ],
    });
    resolveMessages({
      messages: [
        {
          id: 'private',
          role: 'user',
          content_blocks: [{ type: 'text', text: 'Private' }],
          created_at: new Date().toISOString(),
        },
      ],
      has_more: false,
    });
    await Promise.all([list, history]);
    expect(useChatStore.getState().conversations).toEqual([]);
    expect(useChatStore.getState().messagesByConversationId).toEqual({});
    useAuthStore.setState({ token: null, user: null });
  });

  test('ignores late stream callbacks after completion and logout', async () => {
    const mocks = await getMocks();
    let callbacks: ChatStreamCallbacks = {};
    let finish!: () => void;
    mocks.streamChatMessage.mockImplementation(
      async (_id, _text, value: ChatStreamCallbacks) => {
        callbacks = value;
        await new Promise<void>((resolve) => {
          finish = resolve;
        });
      }
    );
    useAuthStore.setState({
      token: 'a',
      user: { id: 'a', username: 'a', email: 'a@example.com' },
    });
    await useChatStore.getState().createConversation('Private');
    const request = useChatStore.getState().sendMessage('Hello');
    callbacks.onComplete?.('reply');
    useAuthStore.setState({ token: null, user: null });
    useAuthStore.setState({
      token: 'b',
      user: { id: 'b', username: 'b', email: 'b@example.com' },
    });
    callbacks.onDelta?.('late private content', 'reply');
    callbacks.onComplete?.('reply');
    finish();
    await request;
    expect(useChatStore.getState().messagesByConversationId).toEqual({});
    expect(useChatStore.getState().streamingMessageId).toBeNull();
    useAuthStore.setState({ token: null, user: null });
  });

  test('does not expose a cached account until the profile verifies its owner', async () => {
    const userB = { id: 'b', username: 'b', email: 'b@example.com' };
    useAuthStore.setState({ token: 'b', user: null });
    localStorage.setItem(
      'chat',
      JSON.stringify({
        version: 1,
        state: {
          accountId: 'a',
          conversations: [
            {
              id: 'a-chat',
              title: 'Private',
              createdAt: '2026-01-01',
              lastMessageAt: '2026-01-01',
            },
          ],
        },
      })
    );
    await useChatStore.persist.rehydrate();
    expect(useChatStore.getState().accountId).toBe('a');
    expect(useChatStore.getState().hasHydrated).toBe(false);
    useAuthStore.setState({ user: userB });
    expect(useChatStore.getState().conversations).toEqual([]);
    expect(useChatStore.getState().accountId).toBe('b');
    expect(useChatStore.getState().hasHydrated).toBe(true);
    useAuthStore.setState({ token: null, user: null });
  });

  test('preserves a hydrated cache when its profile loads for the same account', async () => {
    const userA = { id: 'a', username: 'a', email: 'a@example.com' };
    useAuthStore.setState({ token: 'a', user: null });
    localStorage.setItem(
      'chat',
      JSON.stringify({
        version: 1,
        state: {
          accountId: 'a',
          conversations: [
            {
              id: 'a-chat',
              title: 'Private',
              createdAt: '2026-01-01',
              lastMessageAt: '2026-01-01',
            },
          ],
        },
      })
    );
    await useChatStore.persist.rehydrate();
    expect(useChatStore.getState().hasHydrated).toBe(false);
    useAuthStore.setState({ user: userA });
    expect(useChatStore.getState().conversations).toEqual([
      {
        id: 'a-chat',
        title: 'Private',
        createdAt: '2026-01-01',
        lastMessageAt: '2026-01-01',
      },
    ]);
    expect(useChatStore.getState().hasHydrated).toBe(true);
    useAuthStore.setState({ token: null, user: null });
  });

  test('retains a missing streaming draft once and sorts it with server chats', async () => {
    const mocks = await getMocks();
    const abort = new AbortController();
    useChatStore.setState({
      conversations: [
        {
          id: 'draft',
          title: 'Draft',
          createdAt: '2026-01-01T00:00:00Z',
          lastMessageAt: '2026-01-01T00:00:00Z',
          isLocalOnly: true,
        },
      ],
      activeConversationId: 'draft',
      streamingConversationId: 'draft',
      streamingMessageId: 'reply',
      isStreaming: true,
      _abortController: abort,
      pendingHistoryByConversationId: { draft: null },
    });

    mocks.fetchConversations.mockResolvedValue({
      conversations: [
        {
          id: 'newer',
          title: 'Newer',
          created_at: '2026-01-02T00:00:00Z',
          last_activity_at: '2026-01-02T00:00:00Z',
        },
      ],
    });
    await useChatStore.getState().loadConversations();
    expect(useChatStore.getState().conversations.map((c) => c.id)).toEqual([
      'newer',
      'draft',
    ]);
    expect(abort.signal.aborted).toBe(false);
    useChatStore.getState().cancelPendingAssistantReply();
  });

  test('keeps a failed turn attached to its original server IDs after a repeated prompt', async () => {
    const mocks = await getMocks();
    const now = '2026-01-01T00:00:00Z';
    const user = {
      id: 'local-user',
      conversationId: 'c',
      role: 'user' as const,
      content: 'yes',
      createdAt: now,
    };
    const assistant = {
      id: 'local-reply',
      conversationId: 'c',
      role: 'assistant' as const,
      blocks: [],
      streamError: 'Failed',
      createdAt: now,
    };
    useChatStore.setState({
      messagesByConversationId: { c: [user, assistant] },
      pendingHistoryByConversationId: { c: null },
      terminalHistoryByConversationId: { c: [{ user, assistant }] },
    });
    const message = (id: string, role: 'user' | 'assistant', text: string) => ({
      id,
      role,
      content_blocks: text ? [{ type: 'text', text }] : [],
      created_at: now,
    });
    const original = [
      message('user-1', 'user', 'yes'),
      message('reply-1', 'assistant', ''),
    ];
    mocks.fetchMessages.mockResolvedValueOnce({
      messages: original,
      has_more: false,
    });
    await useChatStore.getState().loadMessages('c');
    mocks.fetchMessages.mockResolvedValueOnce({
      messages: [
        ...original,
        message('user-2', 'user', 'yes'),
        message('reply-2', 'assistant', 'Success'),
      ],
      has_more: false,
    });
    await useChatStore.getState().loadMessages('c');
    const messages = useChatStore.getState().messagesByConversationId.c;
    expect(messages.find((item) => item.id === 'reply-1')?.streamError).toBe(
      'Failed'
    );
    expect(
      messages.find((item) => item.id === 'reply-2')?.streamError
    ).toBeUndefined();
  });

  test('keeps an unsaved terminal turn before newer server messages', async () => {
    const mocks = await getMocks();
    const user = {
      id: 'local-user',
      conversationId: 'c',
      role: 'user' as const,
      content: 'offline',
      createdAt: '2026-01-01T00:00:00Z',
    };
    const assistant = {
      id: 'local-reply',
      conversationId: 'c',
      role: 'assistant' as const,
      blocks: [],
      streamError: 'Offline',
      createdAt: user.createdAt,
    };
    useChatStore.setState({
      messagesByConversationId: { c: [user, assistant] },
      terminalHistoryByConversationId: { c: [{ user, assistant }] },
    });

    mocks.fetchMessages.mockResolvedValue({
      messages: [
        {
          id: 'later',
          role: 'user',
          content_blocks: [{ type: 'text', text: 'next' }],
          created_at: '2026-01-01T00:01:00Z',
        },
      ],
      has_more: false,
    });
    await useChatStore.getState().loadMessages('c');
    expect(
      useChatStore.getState().messagesByConversationId.c.map((item) => item.id)
    ).toEqual(['local-user', 'local-reply', 'later']);
  });

  test('does not attach an unsaved failure to a later identical prompt', async () => {
    const mocks = await getMocks();
    const createdAt = '2026-01-01T00:00:00Z';
    const user = {
      id: 'local-user',
      conversationId: 'c',
      role: 'user' as const,
      content: 'yes',
      createdAt,
    };
    const assistant = {
      id: 'local-reply',
      conversationId: 'c',
      role: 'assistant' as const,
      blocks: [],
      streamError: 'Offline',
      createdAt,
    };
    useChatStore.setState({
      messagesByConversationId: { c: [user, assistant] },
      terminalHistoryByConversationId: {
        c: [{ user, assistant, nextServerAssistantId: 'later-reply' }],
      },
    });

    mocks.fetchMessages.mockResolvedValue({
      messages: [
        {
          id: 'later-user',
          role: 'user',
          content_blocks: [{ type: 'text', text: 'yes' }],
          created_at: '2026-01-01T00:01:00Z',
        },
        {
          id: 'later-reply',
          role: 'assistant',
          content_blocks: [{ type: 'text', text: 'Success' }],
          created_at: '2026-01-01T00:01:01Z',
        },
      ],
      has_more: false,
    });
    await useChatStore.getState().loadMessages('c');
    const messages = useChatStore.getState().messagesByConversationId.c;
    expect(messages.map((message) => message.id)).toEqual([
      'local-user',
      'local-reply',
      'later-user',
      'later-reply',
    ]);
    expect(
      messages.find((message) => message.id === 'later-reply')?.streamError
    ).toBeUndefined();
  });
  test('matches a repeated failed prompt after its previously saved turn', async () => {
    const mocks = await getMocks();
    const createdAt = '2026-01-01T00:00:00Z';
    const user = {
      id: 'local-user',
      conversationId: 'c',
      role: 'user' as const,
      content: 'yes',
      createdAt,
    };
    const assistant = {
      id: 'local-reply',
      conversationId: 'c',
      role: 'assistant' as const,
      blocks: [],
      streamError: 'Failed',
      createdAt,
    };
    useChatStore.setState({
      messagesByConversationId: { c: [user, assistant] },
      terminalHistoryByConversationId: {
        c: [{ user, assistant, previousMessageId: 'old-reply' }],
      },
    });
    const serverMessage = (
      id: string,
      role: 'user' | 'assistant',
      text: string
    ) => ({
      id,
      role,
      content_blocks: text ? [{ type: 'text', text }] : [],
      created_at: createdAt,
    });
    mocks.fetchMessages.mockResolvedValue({
      messages: [
        serverMessage('old-user', 'user', 'yes'),
        serverMessage('old-reply', 'assistant', 'Earlier'),
        serverMessage('new-user', 'user', 'yes'),
        serverMessage('new-reply', 'assistant', ''),
      ],
      has_more: false,
    });
    await useChatStore.getState().loadMessages('c');
    const messages = useChatStore.getState().messagesByConversationId.c;
    expect(
      messages.find((message) => message.id === 'old-reply')?.streamError
    ).toBeUndefined();
    expect(
      messages.find((message) => message.id === 'new-reply')?.streamError
    ).toBe('Failed');
  });

  test('createConversation adds a new conversation and selects it', async () => {
    const { result } = renderHook(() => useChatStore());

    await act(async () => {
      await result.current.createConversation('My Chat');
    });

    expect(result.current.conversations).toHaveLength(1);
    expect(result.current.conversations[0]?.title).toBe('My Chat');
    expect(result.current.activeConversationId).toBe(
      result.current.conversations[0]?.id
    );
    expect(
      result.current.messagesByConversationId[
        result.current.conversations[0]!.id
      ]
    ).toEqual([]);
    expect(result.current.conversations[0]?.recipeContext).toBeUndefined();
    expect(result.current.activeGeneralConversationId).toBe(
      result.current.conversations[0]?.id
    );
  });

  test('resumeRecipeConversation always reconciles with the server and deduplicates its summary', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    act(() => {
      useChatStore.setState({
        conversations: [
          {
            id: 'persisted-context',
            title: 'Persisted',
            createdAt: '2026-09-01T10:00:00Z',
            lastMessageAt: '2026-09-01T10:00:00Z',
            recipeContext: {
              recipeId: 'recipe-1',
              recipeTitle: 'Pasta',
              isCurrent: true,
            },
          },
        ],
        activeConversationId: 'persisted-context',
        activeRecipeConversationIds: {
          'recipe-1': 'persisted-context',
        },
      });
    });
    mocks.resumeRecipeConversation.mockResolvedValue({
      id: 'server-context',
      title: 'Server current',
      created_at: '2026-09-02T10:00:00Z',
      last_activity_at: '2026-09-02T11:00:00Z',
      recipe_context: {
        recipe_id: 'recipe-1',
        recipe_title: 'Pasta',
        is_current: true,
      },
    });
    mocks.fetchMessages.mockResolvedValue({ messages: [], has_more: false });

    await act(async () => {
      await result.current.resumeRecipeConversation('recipe-1');
      await result.current.resumeRecipeConversation('recipe-1');
    });

    expect(mocks.resumeRecipeConversation).toHaveBeenCalledTimes(2);
    expect(result.current.activeConversationId).toBe('server-context');
    expect(result.current.activeRecipeConversationIds['recipe-1']).toBe(
      'server-context'
    );
    expect(
      result.current.conversations.filter(
        (conversation) => conversation.id === 'server-context'
      )
    ).toHaveLength(1);
    expect(
      result.current.conversations.find(
        (conversation) => conversation.id === 'persisted-context'
      )?.recipeContext?.isCurrent
    ).toBe(false);
  });

  test('resumeRecipeConversation ignores a stale route response', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();
    const resolvers = new Map<string, (summary: ConversationSummary) => void>();
    mocks.resumeRecipeConversation.mockImplementation(
      (recipeId: string) =>
        new Promise<ConversationSummary>((resolve) => {
          resolvers.set(recipeId, resolve);
        })
    );
    mocks.fetchMessages.mockResolvedValue({ messages: [], has_more: false });

    const recipeARequest = result.current.resumeRecipeConversation('recipe-a');
    const recipeBRequest = result.current.resumeRecipeConversation('recipe-b');

    await act(async () => {
      resolvers.get('recipe-b')?.({
        id: 'conversation-b',
        title: 'Recipe B',
        created_at: '2026-09-29T10:00:00Z',
        last_activity_at: '2026-09-29T10:00:00Z',
        recipe_context: {
          recipe_id: 'recipe-b',
          recipe_title: 'Recipe B',
          is_current: true,
        },
      });
      await recipeBRequest;
    });
    await act(async () => {
      resolvers.get('recipe-a')?.({
        id: 'conversation-a',
        title: 'Recipe A',
        created_at: '2026-09-29T09:00:00Z',
        last_activity_at: '2026-09-29T09:00:00Z',
        recipe_context: {
          recipe_id: 'recipe-a',
          recipe_title: 'Recipe A',
          is_current: true,
        },
      });
      await recipeARequest;
    });

    expect(result.current.activeConversationId).toBe('conversation-b');
    expect(result.current.confirmedRecipeConversationIds).toEqual({
      'recipe-b': 'conversation-b',
    });
  });

  test('resumeRecipeConversation clears confirmation until the server responds', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();
    act(() => {
      useChatStore.setState({
        conversations: [
          {
            id: 'cached-recipe',
            title: 'Cached',
            createdAt: '2026-09-29T09:00:00Z',
            lastMessageAt: '2026-09-29T09:00:00Z',
            recipeContext: {
              recipeId: 'recipe-1',
              recipeTitle: 'Pasta',
              isCurrent: true,
            },
          },
        ],
        activeConversationId: 'cached-recipe',
        confirmedRecipeConversationIds: {
          'recipe-1': 'cached-recipe',
        },
      });
    });
    mocks.resumeRecipeConversation.mockRejectedValue(new Error('offline'));

    await act(async () => {
      await result.current.resumeRecipeConversation('recipe-1');
    });

    expect(result.current.activeConversationId).toBe('cached-recipe');
    expect(
      result.current.confirmedRecipeConversationIds['recipe-1']
    ).toBeUndefined();
    expect(result.current.error).toBe(
      'Unable to resume this recipe conversation. Please try again.'
    );
  });

  test('loadConversations removes a server-absent contextual selection', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    act(() => {
      useChatStore.setState({
        conversations: [
          {
            id: 'removed-context',
            title: 'Off-page recipe',
            createdAt: '2026-09-20T10:00:00Z',
            lastMessageAt: '2026-09-20T10:00:00Z',
            recipeContext: {
              recipeId: 'removed-recipe',
              recipeTitle: 'Off-page recipe',
              isCurrent: true,
            },
          },
          {
            id: 'removed-general',
            title: 'Off-page general',
            createdAt: '2026-09-19T10:00:00Z',
            lastMessageAt: '2026-09-19T10:00:00Z',
            isLocalOnly: true,
          },
        ],
        activeConversationId: 'removed-context',
        activeGeneralConversationId: 'removed-general',
        activeRecipeConversationIds: {
          'recipe-1': 'stale-recipe-1',
          'removed-recipe': 'removed-context',
        },
        confirmedRecipeConversationIds: {
          'removed-recipe': 'removed-context',
        },
        messagesByConversationId: {
          'removed-context': [],
          'removed-general': [],
        },
        hasPreviousMessagesByConversationId: {
          'removed-context': true,
          'removed-general': false,
        },
      });
    });
    mocks.fetchConversations.mockResolvedValue({
      conversations: [
        {
          id: 'general',
          title: 'General',
          created_at: '2026-09-29T08:00:00Z',
          last_activity_at: '2026-09-29T08:00:00Z',
          recipe_context: null,
        },
        {
          id: 'recipe-1-current',
          title: 'Pasta',
          created_at: '2026-09-29T09:00:00Z',
          last_activity_at: '2026-09-29T09:00:00Z',
          recipe_context: {
            recipe_id: 'recipe-1',
            recipe_title: 'Pasta',
            is_current: true,
          },
        },
        {
          id: 'recipe-1-older',
          title: 'Older pasta',
          created_at: '2026-09-28T09:00:00Z',
          last_activity_at: '2026-09-28T09:00:00Z',
          recipe_context: {
            recipe_id: 'recipe-1',
            recipe_title: 'Pasta',
            is_current: false,
          },
        },
        {
          id: 'recipe-2-current',
          title: 'Soup',
          created_at: '2026-09-29T10:00:00Z',
          last_activity_at: '2026-09-29T10:00:00Z',
          recipe_context: {
            recipe_id: 'recipe-2',
            recipe_title: 'Soup',
            is_current: true,
          },
        },
      ],
      total: 4,
      has_more: false,
    });

    await act(async () => {
      await result.current.loadConversations();
    });

    expect(result.current.activeRecipeConversationIds).toEqual({
      'recipe-1': 'recipe-1-current',
      'recipe-2': 'recipe-2-current',
    });
    expect(result.current.activeGeneralConversationId).toBe('removed-general');
    expect(result.current.activeConversationId).toBeNull();
    expect(result.current.confirmedRecipeConversationIds).toEqual({});
    expect(result.current.messagesByConversationId).toEqual({
      'removed-general': [],
    });
    expect(result.current.hasPreviousMessagesByConversationId).toEqual({
      'removed-general': false,
    });
    expect(
      result.current.conversations.some(
        (conversation) => conversation.id === 'removed-context'
      )
    ).toBe(false);
  });

  test('loadConversations switches to a server-replaced contextual selection', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    act(() => {
      useChatStore.setState({
        conversations: [
          {
            id: 'stale-context',
            title: 'Earlier Pasta chat',
            createdAt: '2026-09-29T08:00:00Z',
            lastMessageAt: '2026-09-29T08:00:00Z',
            recipeContext: {
              recipeId: 'recipe-1',
              recipeTitle: 'Pasta',
              isCurrent: true,
            },
          },
        ],
        activeConversationId: 'stale-context',
        activeRecipeConversationIds: { 'recipe-1': 'stale-context' },
        confirmedRecipeConversationIds: { 'recipe-1': 'stale-context' },
        messagesByConversationId: { 'stale-context': [] },
        hasPreviousMessagesByConversationId: { 'stale-context': true },
      });
    });
    mocks.fetchConversations.mockResolvedValue({
      conversations: [
        {
          id: 'server-current',
          title: 'Latest Pasta chat',
          created_at: '2026-09-29T10:00:00Z',
          last_activity_at: '2026-09-29T10:00:00Z',
          recipe_context: {
            recipe_id: 'recipe-1',
            recipe_title: 'Pasta',
            is_current: true,
          },
        },
      ],
      total: 1,
      has_more: false,
    });

    await act(async () => {
      await result.current.loadConversations();
    });

    expect(result.current.activeConversationId).toBe('server-current');
    expect(result.current.activeRecipeConversationIds).toEqual({
      'recipe-1': 'server-current',
    });
    expect(result.current.confirmedRecipeConversationIds).toEqual({
      'recipe-1': 'server-current',
    });
    expect(result.current.messagesByConversationId).toEqual({});
    expect(result.current.hasPreviousMessagesByConversationId).toEqual({});
    expect(result.current.conversations).toHaveLength(1);
    expect(result.current.conversations[0]?.id).toBe('server-current');
  });

  test('loadConversations preserves only the selected local-first general conversation', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    await act(async () => {
      await result.current.createConversation('Older local chat');
      await result.current.createConversation('Selected local chat');
    });
    const selectedLocalId = result.current.activeGeneralConversationId;
    mocks.fetchConversations.mockResolvedValue({
      conversations: [
        {
          id: 'recipe-current',
          title: 'Pasta',
          created_at: '2026-09-29T09:00:00Z',
          last_activity_at: '2026-09-29T09:00:00Z',
          recipe_context: {
            recipe_id: 'recipe-1',
            recipe_title: 'Pasta',
            is_current: true,
          },
        },
      ],
      total: 1,
      has_more: false,
    });

    await act(async () => {
      await result.current.loadConversations();
    });

    expect(result.current.activeConversationId).toBe(selectedLocalId);
    expect(result.current.activeGeneralConversationId).toBe(selectedLocalId);
    expect(
      result.current.conversations.find(
        (conversation) => conversation.id === selectedLocalId
      )
    ).toMatchObject({
      title: 'Selected local chat',
      isLocalOnly: true,
    });
    expect(
      result.current.conversations.some(
        (conversation) => conversation.title === 'Older local chat'
      )
    ).toBe(false);
    expect(result.current.activeRecipeConversationIds).toEqual({
      'recipe-1': 'recipe-current',
    });
  });

  test('createRecipeConversation persists a contextual thread without changing the general selection', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    await act(async () => {
      await result.current.createConversation('General');
    });
    const generalId = result.current.activeConversationId;
    mocks.createRecipeConversation.mockResolvedValue({
      id: 'context-new',
      title: null,
      created_at: '2026-09-02T10:00:00Z',
      last_activity_at: '2026-09-02T10:00:00Z',
      recipe_context: {
        recipe_id: 'recipe-1',
        recipe_title: 'Pasta',
        is_current: true,
      },
    });

    await act(async () => {
      await result.current.createRecipeConversation('recipe-1');
    });

    expect(result.current.activeConversationId).toBe('context-new');
    expect(result.current.activeGeneralConversationId).toBe(generalId);
    expect(result.current.messagesByConversationId['context-new']).toEqual([]);
  });

  test('creates contextual threads per recipe without crossing selections', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    await act(async () => {
      await result.current.createConversation('General');
    });
    const generalId = result.current.activeGeneralConversationId;
    mocks.createRecipeConversation
      .mockResolvedValueOnce({
        id: 'recipe-1-context',
        title: 'Pasta',
        created_at: '2026-09-29T10:00:00Z',
        last_activity_at: '2026-09-29T10:00:00Z',
        recipe_context: {
          recipe_id: 'recipe-1',
          recipe_title: 'Pasta',
          is_current: true,
        },
      })
      .mockResolvedValueOnce({
        id: 'recipe-2-context',
        title: 'Soup',
        created_at: '2026-09-29T11:00:00Z',
        last_activity_at: '2026-09-29T11:00:00Z',
        recipe_context: {
          recipe_id: 'recipe-2',
          recipe_title: 'Soup',
          is_current: true,
        },
      });

    await act(async () => {
      await result.current.createRecipeConversation('recipe-1');
      await result.current.createRecipeConversation('recipe-2');
    });

    expect(mocks.createRecipeConversation.mock.calls).toEqual([
      ['recipe-1'],
      ['recipe-2'],
    ]);
    expect(result.current.activeRecipeConversationIds).toEqual({
      'recipe-1': 'recipe-1-context',
      'recipe-2': 'recipe-2-context',
    });
    expect(result.current.activeGeneralConversationId).toBe(generalId);
    expect(result.current.activeConversationId).toBe('recipe-2-context');
  });

  test('general New Chat stays context-free after a contextual selection', async () => {
    const { result } = renderHook(() => useChatStore());

    act(() => {
      useChatStore.setState({
        conversations: [
          {
            id: 'recipe-context',
            title: 'Pasta',
            createdAt: '2026-09-29T10:00:00Z',
            lastMessageAt: '2026-09-29T10:00:00Z',
            recipeContext: {
              recipeId: 'recipe-1',
              recipeTitle: 'Pasta',
              isCurrent: true,
            },
          },
        ],
        activeConversationId: 'recipe-context',
        activeRecipeConversationIds: {
          'recipe-1': 'recipe-context',
        },
      });
    });

    await act(async () => {
      await result.current.createConversation('General after recipe');
    });

    const general = result.current.conversations[0];
    expect(general?.title).toBe('General after recipe');
    expect(general?.recipeContext).toBeUndefined();
    expect(result.current.activeGeneralConversationId).toBe(general?.id);
    expect(result.current.activeRecipeConversationIds).toEqual({
      'recipe-1': 'recipe-context',
    });
  });

  test('switchConversation selects contextual history before loading messages', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();
    const callOrder: string[] = [];

    act(() => {
      useChatStore.setState({
        conversations: [
          {
            id: 'context-old',
            title: 'Older',
            createdAt: '2026-09-01T10:00:00Z',
            lastMessageAt: '2026-09-01T10:00:00Z',
            recipeContext: {
              recipeId: 'recipe-1',
              recipeTitle: 'Pasta',
              isCurrent: false,
            },
          },
        ],
      });
    });
    mocks.selectRecipeConversation.mockImplementation(async () => {
      callOrder.push('select');
      return {
        id: 'context-old',
        title: 'Older',
        created_at: '2026-09-01T10:00:00Z',
        last_activity_at: '2026-09-02T10:00:00Z',
        recipe_context: {
          recipe_id: 'recipe-1',
          recipe_title: 'Pasta',
          is_current: true,
        },
      };
    });
    mocks.fetchMessages.mockImplementation(async () => {
      callOrder.push('messages');
      return { messages: [], has_more: false };
    });

    await act(async () => {
      await result.current.switchConversation('context-old');
    });

    expect(callOrder).toEqual(['select', 'messages']);
    expect(result.current.activeConversationId).toBe('context-old');
    expect(result.current.conversations[0]?.recipeContext?.isCurrent).toBe(
      true
    );
  });

  test('removes inaccessible recipe state and surfaces an explicit error without general fallback', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    act(() => {
      useChatStore.setState({
        conversations: [
          {
            id: 'general',
            title: 'General',
            createdAt: '2026-09-01T09:00:00Z',
            lastMessageAt: '2026-09-01T09:00:00Z',
          },
          {
            id: 'stale-context',
            title: 'Stale',
            createdAt: '2026-09-01T10:00:00Z',
            lastMessageAt: '2026-09-01T10:00:00Z',
            recipeContext: {
              recipeId: 'recipe-1',
              recipeTitle: 'Pasta',
              isCurrent: true,
            },
          },
        ],
        // A persisted general selection must not become a success-shaped
        // fallback when opening the recipe fails.
        activeConversationId: 'general',
        activeGeneralConversationId: 'general',
        activeRecipeConversationIds: { 'recipe-1': 'stale-context' },
        messagesByConversationId: {
          'stale-context': [
            {
              id: 'message-1',
              conversationId: 'stale-context',
              role: 'user',
              content: 'secret context',
              createdAt: '2026-09-01T10:01:00Z',
            },
          ],
        },
      });
    });
    mocks.resumeRecipeConversation.mockRejectedValue(
      new ApiErrorImpl('Forbidden', 403, 'http_error')
    );

    await act(async () => {
      await result.current.resumeRecipeConversation('recipe-1');
    });

    expect(result.current.activeConversationId).toBeNull();
    expect(result.current.activeGeneralConversationId).toBe('general');
    expect(result.current.conversations.map(({ id }) => id)).toEqual([
      'general',
    ]);
    expect(
      result.current.messagesByConversationId['stale-context']
    ).toBeUndefined();
    expect(
      result.current.activeRecipeConversationIds['recipe-1']
    ).toBeUndefined();
    expect(result.current.error).toContain('no longer available');
    expect(mocks.fetchMessages).not.toHaveBeenCalled();
  });

  test('cleans up confirmed inaccessible state for create and select failures', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();
    const seedRecipeState = () => {
      useChatStore.setState({
        conversations: [
          {
            id: 'recipe-context',
            title: 'Pasta',
            createdAt: '2026-09-29T10:00:00Z',
            lastMessageAt: '2026-09-29T10:00:00Z',
            recipeContext: {
              recipeId: 'recipe-1',
              recipeTitle: 'Pasta',
              isCurrent: true,
            },
          },
        ],
        activeConversationId: 'recipe-context',
        activeRecipeConversationIds: { 'recipe-1': 'recipe-context' },
        messagesByConversationId: { 'recipe-context': [] },
        error: null,
      });
    };

    act(seedRecipeState);
    mocks.createRecipeConversation.mockRejectedValueOnce(
      new ApiErrorImpl('Not found', 404, 'http_error')
    );
    await act(async () => {
      await result.current.createRecipeConversation('recipe-1');
    });
    expect(result.current.activeConversationId).toBeNull();
    expect(result.current.conversations).toEqual([]);
    expect(result.current.activeRecipeConversationIds).toEqual({});

    act(seedRecipeState);
    mocks.selectRecipeConversation.mockRejectedValueOnce(
      new ApiErrorImpl('Forbidden', 403, 'http_error')
    );
    await act(async () => {
      await result.current.switchConversation('recipe-context');
    });
    expect(result.current.activeConversationId).toBeNull();
    expect(result.current.conversations).toEqual([]);
    expect(result.current.activeRecipeConversationIds).toEqual({});
    expect(mocks.fetchMessages).not.toHaveBeenCalled();
  });

  test('recovers from an inaccessible recipe error on a later successful resume', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();
    mocks.resumeRecipeConversation
      .mockRejectedValueOnce(new ApiErrorImpl('Not found', 404, 'http_error'))
      .mockResolvedValueOnce({
        id: 'recipe-recovered',
        title: 'Recovered recipe chat',
        created_at: '2026-09-29T12:00:00Z',
        last_activity_at: '2026-09-29T12:00:00Z',
        recipe_context: {
          recipe_id: 'recipe-1',
          recipe_title: 'Pasta',
          is_current: true,
        },
      });
    mocks.fetchMessages.mockResolvedValue({ messages: [], has_more: false });

    await act(async () => {
      await result.current.resumeRecipeConversation('recipe-1');
    });
    expect(result.current.error).toContain('no longer available');
    expect(result.current.activeConversationId).toBeNull();

    await act(async () => {
      await result.current.resumeRecipeConversation('recipe-1');
    });

    expect(result.current.error).toBeNull();
    expect(result.current.activeConversationId).toBe('recipe-recovered');
    expect(result.current.activeRecipeConversationIds['recipe-1']).toBe(
      'recipe-recovered'
    );
    expect(mocks.fetchMessages).toHaveBeenCalledWith(
      'recipe-recovered',
      expect.any(Number)
    );
  });

  test('unconfirms an inaccessible recipe even when it has a local reply', async () => {
    const mocks = await getMocks();
    const createdAt = '2026-01-01T00:00:00Z';
    const controller = new AbortController();
    useChatStore.setState({
      conversations: [
        {
          id: 'recipe-chat',
          title: 'Soup',
          createdAt,
          lastMessageAt: createdAt,
          recipeContext: {
            recipeId: 'recipe',
            recipeTitle: 'Soup',
            isCurrent: true,
          },
        },
      ],
      activeConversationId: 'recipe-chat',
      confirmedRecipeConversationIds: { recipe: 'recipe-chat' },
      pendingHistoryByConversationId: { 'recipe-chat': null },
      streamingConversationId: 'recipe-chat',
      streamingMessageId: 'reply',
      isStreaming: true,
      _abortController: controller,
      messagesByConversationId: {
        'recipe-chat': [
          {
            id: 'user',
            conversationId: 'recipe-chat',
            role: 'user',
            content: 'hello',
            createdAt,
          },
          {
            id: 'reply',
            conversationId: 'recipe-chat',
            role: 'assistant',
            blocks: [],
            createdAt,
            isStreaming: true,
          },
        ],
      },
    });
    mocks.resumeRecipeConversation.mockRejectedValue(
      new ApiErrorImpl('Not found', 404, 'http_error')
    );
    await useChatStore.getState().resumeRecipeConversation('recipe');
    expect(controller.signal.aborted).toBe(true);
    expect(
      useChatStore.getState().confirmedRecipeConversationIds.recipe
    ).toBeUndefined();
    expect(useChatStore.getState().error).toContain('no longer available');
    mocks.fetchConversations.mockResolvedValue({ conversations: [] });
    await useChatStore.getState().loadConversations();
    expect(
      useChatStore.getState().confirmedRecipeConversationIds.recipe
    ).toBeUndefined();
  });

  test('does not abort a different recipe stream when selecting deleted history', async () => {
    const mocks = await getMocks();
    const createdAt = '2026-01-01T00:00:00Z';
    const controller = new AbortController();
    const recipeContext = {
      recipeId: 'recipe',
      recipeTitle: 'Soup',
      isCurrent: true,
    };
    useChatStore.setState({
      conversations: [
        {
          id: 'current',
          title: 'Current',
          createdAt,
          lastMessageAt: createdAt,
          recipeContext,
        },
        {
          id: 'deleted',
          title: 'Old',
          createdAt,
          lastMessageAt: createdAt,
          recipeContext: { ...recipeContext, isCurrent: false },
        },
      ],
      activeConversationId: 'current',
      confirmedRecipeConversationIds: { recipe: 'current' },
      streamingConversationId: 'current',
      streamingMessageId: 'reply',
      isStreaming: true,
      _abortController: controller,
    });
    mocks.selectRecipeConversation.mockRejectedValue(
      new ApiErrorImpl('Not found', 404, 'http_error')
    );
    expect(await useChatStore.getState().switchConversation('deleted')).toBe(
      false
    );
    expect(controller.signal.aborted).toBe(false);
    expect(useChatStore.getState().confirmedRecipeConversationIds.recipe).toBe(
      'current'
    );
    useChatStore.getState().cancelPendingAssistantReply();
  });

  test('does not resume an older terminal recipe thread after the current thread changes', async () => {
    const mocks = await getMocks();
    const createdAt = '2026-01-01T00:00:00Z';
    useChatStore.setState({
      conversations: [
        {
          id: 'old',
          title: 'Old',
          createdAt,
          lastMessageAt: createdAt,
          recipeContext: {
            recipeId: 'recipe',
            recipeTitle: 'Soup',
            isCurrent: false,
          },
        },
        {
          id: 'current',
          title: 'Current',
          createdAt,
          lastMessageAt: createdAt,
          recipeContext: {
            recipeId: 'recipe',
            recipeTitle: 'Soup',
            isCurrent: true,
          },
        },
        {
          id: 'general',
          title: 'General',
          createdAt,
          lastMessageAt: createdAt,
        },
      ],
      activeConversationId: 'general',
      confirmedRecipeConversationIds: { recipe: 'current' },
      pendingHistoryByConversationId: { old: null },
    });
    mocks.resumeRecipeConversation.mockRejectedValue(new Error('offline'));
    await useChatStore.getState().resumeRecipeConversation('recipe');
    expect(useChatStore.getState().activeConversationId).not.toBe('old');
    expect(
      useChatStore.getState().confirmedRecipeConversationIds.recipe
    ).not.toBe('old');
  });

  test('preserves recipe state and permits retry after a network resume failure', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();
    const conversation = {
      id: 'recipe-current',
      title: 'Pasta',
      createdAt: '2026-09-29T10:00:00Z',
      lastMessageAt: '2026-09-29T10:00:00Z',
      recipeContext: {
        recipeId: 'recipe-1',
        recipeTitle: 'Pasta',
        isCurrent: true,
      },
    };
    act(() => {
      useChatStore.setState({
        conversations: [conversation],
        activeConversationId: conversation.id,
        activeRecipeConversationIds: { 'recipe-1': conversation.id },
        messagesByConversationId: { [conversation.id]: [] },
      });
    });
    mocks.resumeRecipeConversation
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockResolvedValueOnce({
        id: conversation.id,
        title: conversation.title,
        created_at: conversation.createdAt,
        last_activity_at: conversation.lastMessageAt,
        recipe_context: {
          recipe_id: 'recipe-1',
          recipe_title: 'Pasta',
          is_current: true,
        },
      });
    mocks.fetchMessages.mockResolvedValue({ messages: [], has_more: false });

    await act(async () => {
      await result.current.resumeRecipeConversation('recipe-1');
    });

    expect(result.current.activeConversationId).toBe(conversation.id);
    expect(result.current.activeRecipeConversationIds).toEqual({
      'recipe-1': conversation.id,
    });
    expect(result.current.conversations).toEqual([conversation]);
    expect(result.current.error).toContain('Please try again');

    await act(async () => {
      await result.current.resumeRecipeConversation('recipe-1');
    });
    expect(mocks.resumeRecipeConversation).toHaveBeenCalledTimes(2);
    expect(result.current.error).toBeNull();
  });

  test('preserves recipe state and permits retry after a 500 create failure', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();
    act(() => {
      useChatStore.setState({
        activeConversationId: 'recipe-current',
        activeRecipeConversationIds: { 'recipe-1': 'recipe-current' },
        conversations: [
          {
            id: 'recipe-current',
            title: 'Pasta',
            createdAt: '2026-09-29T10:00:00Z',
            lastMessageAt: '2026-09-29T10:00:00Z',
            recipeContext: {
              recipeId: 'recipe-1',
              recipeTitle: 'Pasta',
              isCurrent: true,
            },
          },
        ],
      });
    });
    mocks.createRecipeConversation
      .mockRejectedValueOnce(
        new ApiErrorImpl('Server error', 500, 'http_error')
      )
      .mockResolvedValueOnce({
        id: 'recipe-new',
        title: 'Pasta',
        created_at: '2026-09-29T11:00:00Z',
        last_activity_at: '2026-09-29T11:00:00Z',
        recipe_context: {
          recipe_id: 'recipe-1',
          recipe_title: 'Pasta',
          is_current: true,
        },
      });

    await act(async () => {
      await result.current.createRecipeConversation('recipe-1');
    });
    expect(result.current.activeConversationId).toBe('recipe-current');
    expect(result.current.activeRecipeConversationIds['recipe-1']).toBe(
      'recipe-current'
    );
    expect(result.current.error).toContain('Please try again');

    await act(async () => {
      await result.current.createRecipeConversation('recipe-1');
    });
    expect(mocks.createRecipeConversation).toHaveBeenCalledTimes(2);
    expect(result.current.activeConversationId).toBe('recipe-new');
    expect(result.current.error).toBeNull();
  });

  test('preserves recipe state and permits retry after a 500 select failure', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();
    act(() => {
      useChatStore.setState({
        activeConversationId: 'context-current',
        activeRecipeConversationIds: { 'recipe-1': 'context-current' },
        conversations: [
          {
            id: 'context-current',
            title: 'Current',
            createdAt: '2026-09-29T11:00:00Z',
            lastMessageAt: '2026-09-29T11:00:00Z',
            recipeContext: {
              recipeId: 'recipe-1',
              recipeTitle: 'Pasta',
              isCurrent: true,
            },
          },
          {
            id: 'context-old',
            title: 'Older',
            createdAt: '2026-09-28T10:00:00Z',
            lastMessageAt: '2026-09-28T10:00:00Z',
            recipeContext: {
              recipeId: 'recipe-1',
              recipeTitle: 'Pasta',
              isCurrent: false,
            },
          },
        ],
      });
    });
    mocks.selectRecipeConversation
      .mockRejectedValueOnce(
        new ApiErrorImpl('Server error', 500, 'http_error')
      )
      .mockResolvedValueOnce({
        id: 'context-old',
        title: 'Older',
        created_at: '2026-09-28T10:00:00Z',
        last_activity_at: '2026-09-29T12:00:00Z',
        recipe_context: {
          recipe_id: 'recipe-1',
          recipe_title: 'Pasta',
          is_current: true,
        },
      });
    mocks.fetchMessages.mockResolvedValue({ messages: [], has_more: false });

    await act(async () => {
      await result.current.switchConversation('context-old');
    });
    expect(result.current.activeConversationId).toBe('context-current');
    expect(result.current.activeRecipeConversationIds['recipe-1']).toBe(
      'context-current'
    );
    expect(result.current.error).toContain('Please try again');

    await act(async () => {
      await result.current.switchConversation('context-old');
    });
    expect(mocks.selectRecipeConversation).toHaveBeenCalledTimes(2);
    expect(result.current.activeConversationId).toBe('context-old');
    expect(result.current.error).toBeNull();
  });

  test('rehydrates older persisted general conversations without recipe metadata', async () => {
    localStorage.setItem(
      'chat',
      JSON.stringify({
        state: {
          conversations: [
            {
              id: 'legacy-general',
              title: 'Legacy',
              createdAt: '2026-09-01T10:00:00Z',
              lastMessageAt: '2026-09-01T10:00:00Z',
            },
          ],
          activeConversationId: 'legacy-general',
          messagesByConversationId: {},
          hasPreviousMessagesByConversationId: {},
        },
        version: 0,
      })
    );

    await act(async () => {
      await useChatStore.persist.rehydrate();
    });

    expect(
      useChatStore.getState().conversations[0]?.recipeContext
    ).toBeUndefined();
    expect(useChatStore.getState().activeRecipeConversationIds).toEqual({});
  });

  test('keeps a legacy persisted general draft through the first list refresh', async () => {
    const mocks = await getMocks();
    localStorage.setItem(
      'chat',
      JSON.stringify({
        state: {
          accountId: 'test-user',
          conversations: [
            {
              id: 'legacy-draft',
              title: 'Draft',
              createdAt: '2026-09-01T10:00:00Z',
              lastMessageAt: '2026-09-01T10:00:00Z',
            },
            {
              id: 'legacy-sent',
              title: 'Sent',
              createdAt: '2026-09-01T09:00:00Z',
              lastMessageAt: '2026-09-01T09:00:00Z',
            },
          ],
          activeConversationId: 'legacy-draft',
          activeGeneralConversationId: 'legacy-draft',
          messagesByConversationId: {
            'legacy-draft': [],
            'legacy-sent': [
              {
                id: 'm1',
                conversationId: 'legacy-sent',
                role: 'user',
                content: 'Hi',
                createdAt: '2026-09-01T09:00:00Z',
              },
            ],
          },
          hasPreviousMessagesByConversationId: {},
        },
        version: 0,
      })
    );

    await act(async () => {
      await useChatStore.persist.rehydrate();
    });

    const rehydrated = useChatStore.getState().conversations;
    expect(rehydrated.find((c) => c.id === 'legacy-draft')?.isLocalOnly).toBe(
      true
    );
    expect(
      rehydrated.find((c) => c.id === 'legacy-sent')?.isLocalOnly
    ).toBeUndefined();

    mocks.fetchConversations.mockResolvedValueOnce({
      conversations: [],
      total: 0,
      limit: 50,
      offset: 0,
      has_more: false,
    });
    await act(async () => {
      await useChatStore.getState().loadConversations();
    });

    expect(useChatStore.getState().activeConversationId).toBe('legacy-draft');
    expect(
      useChatStore
        .getState()
        .conversations.map((conversation) => conversation.id)
    ).toEqual(['legacy-draft']);
  });

  test('createRecipeConversation shares an in-flight create and ignores a superseded response', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();
    const resolvers: Array<(summary: ConversationSummary) => void> = [];
    mocks.createRecipeConversation.mockImplementation(
      () =>
        new Promise<ConversationSummary>((resolve) => {
          resolvers.push(resolve);
        })
    );
    const recipeSummary = (
      id: string,
      recipeId: string
    ): ConversationSummary => ({
      id,
      title: id,
      created_at: '2026-09-29T10:00:00Z',
      last_activity_at: '2026-09-29T10:00:00Z',
      recipe_context: {
        recipe_id: recipeId,
        recipe_title: recipeId,
        is_current: true,
      },
    });

    const firstClick = result.current.createRecipeConversation('recipe-a');
    const secondClick = result.current.createRecipeConversation('recipe-a');
    expect(secondClick).toBe(firstClick);
    expect(mocks.createRecipeConversation).toHaveBeenCalledTimes(1);

    const recipeBCreate = result.current.createRecipeConversation('recipe-b');
    expect(mocks.createRecipeConversation).toHaveBeenCalledTimes(2);

    await act(async () => {
      resolvers[1]?.(recipeSummary('conversation-b', 'recipe-b'));
      await recipeBCreate;
    });
    await act(async () => {
      resolvers[0]?.(recipeSummary('conversation-a', 'recipe-a'));
      await firstClick;
    });

    expect(result.current.activeConversationId).toBe('conversation-b');
    expect(result.current.confirmedRecipeConversationIds).toEqual({
      'recipe-b': 'conversation-b',
    });
    expect(result.current.isLoading).toBe(false);
  });

  test('switchConversation serializes same-recipe selections and applies only the latest', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();
    const resolvers = new Map<string, (summary: ConversationSummary) => void>();
    mocks.selectRecipeConversation.mockImplementation(
      (conversationId: string) =>
        new Promise<ConversationSummary>((resolve) => {
          resolvers.set(conversationId, resolve);
        })
    );
    mocks.fetchMessages.mockResolvedValue({ messages: [], has_more: false });
    const recipeThread = (id: string, isCurrent: boolean) => ({
      id,
      title: id,
      createdAt: '2026-09-29T10:00:00Z',
      lastMessageAt: '2026-09-29T10:00:00Z',
      recipeContext: {
        recipeId: 'recipe-1',
        recipeTitle: 'Pasta',
        isCurrent,
      },
    });
    const summary = (id: string): ConversationSummary => ({
      id,
      title: id,
      created_at: '2026-09-29T10:00:00Z',
      last_activity_at: '2026-09-29T10:00:00Z',
      recipe_context: {
        recipe_id: 'recipe-1',
        recipe_title: 'Pasta',
        is_current: true,
      },
    });
    act(() => {
      useChatStore.setState({
        conversations: [
          recipeThread('thread-a', true),
          recipeThread('thread-b', false),
        ],
      });
    });

    const selectA = result.current.switchConversation('thread-a');
    const selectB = result.current.switchConversation('thread-b');
    expect(mocks.selectRecipeConversation).toHaveBeenCalledTimes(1);
    expect(mocks.selectRecipeConversation).toHaveBeenCalledWith('thread-a');

    let selectedA: boolean | undefined;
    await act(async () => {
      resolvers.get('thread-a')?.(summary('thread-a'));
      selectedA = await selectA;
    });
    expect(selectedA).toBe(false);
    expect(mocks.selectRecipeConversation).toHaveBeenLastCalledWith('thread-b');

    let selectedB: boolean | undefined;
    await act(async () => {
      resolvers.get('thread-b')?.(summary('thread-b'));
      selectedB = await selectB;
    });

    expect(selectedB).toBe(true);
    expect(result.current.activeConversationId).toBe('thread-b');
    expect(result.current.confirmedRecipeConversationIds).toEqual({
      'recipe-1': 'thread-b',
    });
    expect(mocks.fetchMessages).toHaveBeenCalledTimes(1);
    expect(mocks.fetchMessages).toHaveBeenCalledWith('thread-b', 200);
  });

  test('switchConversation keeps the previous thread when another recipe is inaccessible', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();
    mocks.selectRecipeConversation.mockRejectedValueOnce(
      new ApiErrorImpl('Not found', 404, 'http_error')
    );
    act(() => {
      useChatStore.setState({
        conversations: [
          {
            id: 'thread-a',
            title: 'A',
            createdAt: '2026-09-29T10:00:00Z',
            lastMessageAt: '2026-09-29T10:00:00Z',
            recipeContext: {
              recipeId: 'recipe-a',
              recipeTitle: 'A',
              isCurrent: true,
            },
          },
          {
            id: 'thread-b',
            title: 'B',
            createdAt: '2026-09-29T10:00:00Z',
            lastMessageAt: '2026-09-29T10:00:00Z',
            recipeContext: {
              recipeId: 'recipe-b',
              recipeTitle: 'B',
              isCurrent: true,
            },
          },
        ],
        activeConversationId: 'thread-a',
        confirmedRecipeConversationIds: { 'recipe-a': 'thread-a' },
      });
    });

    let selected: boolean | undefined;
    await act(async () => {
      selected = await result.current.switchConversation('thread-b');
    });

    expect(selected).toBe(false);
    expect(result.current.activeConversationId).toBe('thread-a');
    expect(result.current.conversations.map((c) => c.id)).toEqual(['thread-a']);
    expect(result.current.error).toBe(
      'This recipe conversation is no longer available. Return to the recipe and try again.'
    );
  });

  test('switchConversation updates activeConversationId', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    // Mock empty messages response
    mocks.fetchMessages.mockResolvedValue({ messages: [], has_more: false });

    await act(async () => {
      await result.current.createConversation('Chat 1');
    });

    const convoId = result.current.conversations[0]!.id;

    await act(async () => {
      await result.current.switchConversation(convoId);
    });

    expect(result.current.activeConversationId).toBe(convoId);
  });

  test('switchConversation always reloads messages from server even when cached', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    mocks.fetchMessages.mockResolvedValue({ messages: [], has_more: false });

    const convoId = 'cached-conv';

    // Pre-populate cache so the old skip-if-cached code would have returned early
    act(() => {
      useChatStore.setState({
        conversations: [
          {
            id: convoId,
            title: 'Cached',
            createdAt: new Date().toISOString(),
            lastMessageAt: new Date().toISOString(),
          },
        ],
        messagesByConversationId: {
          [convoId]: [
            {
              id: 'm1',
              conversationId: convoId,
              role: 'user',
              content: 'cached message',
              createdAt: new Date().toISOString(),
            },
          ],
        },
      });
    });

    await act(async () => {
      await result.current.switchConversation(convoId);
    });

    // fetchMessages must be called even though the conversation had cached messages
    expect(mocks.fetchMessages).toHaveBeenCalledWith(convoId, 200);
  });

  test('loadMessages stores has_more=true in hasPreviousMessagesByConversationId', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    const conversationId = 'conv-paginated';
    mocks.fetchMessages.mockResolvedValue({
      messages: [
        {
          id: 'msg-1',
          role: 'user',
          content_blocks: [{ type: 'text', text: 'Hello' }],
          created_at: '2026-01-17T10:00:00Z',
        },
      ],
      has_more: true,
    });

    await act(async () => {
      await result.current.loadMessages(conversationId);
    });

    expect(
      useChatStore.getState().hasPreviousMessagesByConversationId[
        conversationId
      ]
    ).toBe(true);
  });

  test('loadMessages stores has_more=false in hasPreviousMessagesByConversationId', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    const conversationId = 'conv-complete';
    mocks.fetchMessages.mockResolvedValue({ messages: [], has_more: false });

    await act(async () => {
      await result.current.loadMessages(conversationId);
    });

    expect(
      useChatStore.getState().hasPreviousMessagesByConversationId[
        conversationId
      ]
    ).toBe(false);
  });

  test('loadMoreMessages fetches with the oldest message id as before_id cursor', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    const conversationId = 'conv-more';
    const oldestMsgId = 'msg-oldest';

    act(() => {
      useChatStore.setState({
        activeConversationId: conversationId,
        messagesByConversationId: {
          [conversationId]: [
            {
              id: oldestMsgId,
              conversationId,
              role: 'user',
              content: 'oldest',
              createdAt: '2026-01-17T10:00:00Z',
            },
            {
              id: 'msg-newer',
              conversationId,
              role: 'assistant',
              content: 'newer',
              createdAt: '2026-01-17T10:01:00Z',
            },
          ],
        },
        hasPreviousMessagesByConversationId: { [conversationId]: true },
        oldestServerMessageIdByConversationId: {
          [conversationId]: oldestMsgId,
        },
      });
    });

    mocks.fetchMessages.mockResolvedValue({
      messages: [
        {
          id: 'msg-even-older',
          role: 'user',
          content_blocks: [{ type: 'text', text: 'Even older' }],
          created_at: '2026-01-17T09:59:00Z',
        },
      ],
      has_more: false,
    });

    await act(async () => {
      await result.current.loadMoreMessages(conversationId);
    });

    // Must pass the oldest message id as the cursor
    expect(mocks.fetchMessages).toHaveBeenCalledWith(
      conversationId,
      200,
      oldestMsgId
    );
  });

  test('loadMoreMessages prepends older messages before existing ones', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    const conversationId = 'conv-prepend';

    act(() => {
      useChatStore.setState({
        messagesByConversationId: {
          [conversationId]: [
            {
              id: 'msg-recent',
              conversationId,
              role: 'user',
              content: 'recent',
              createdAt: '2026-01-17T10:05:00Z',
            },
          ],
        },
        hasPreviousMessagesByConversationId: { [conversationId]: true },
        oldestServerMessageIdByConversationId: {
          [conversationId]: 'msg-recent',
        },
      });
    });

    mocks.fetchMessages.mockResolvedValue({
      messages: [
        {
          id: 'msg-old-1',
          role: 'user',
          content_blocks: [{ type: 'text', text: 'Old 1' }],
          created_at: '2026-01-17T09:00:00Z',
        },
        {
          id: 'msg-old-2',
          role: 'assistant',
          content_blocks: [{ type: 'text', text: 'Old 2' }],
          created_at: '2026-01-17T09:30:00Z',
        },
      ],
      has_more: false,
    });

    await act(async () => {
      await result.current.loadMoreMessages(conversationId);
    });

    const messages =
      useChatStore.getState().messagesByConversationId[conversationId]!;

    // Older messages come first, then the existing recent message
    expect(messages).toHaveLength(3);
    expect(messages[0]?.id).toBe('msg-old-1');
    expect(messages[1]?.id).toBe('msg-old-2');
    expect(messages[2]?.id).toBe('msg-recent');

    // has_more updated to false now that we reached the beginning
    expect(
      useChatStore.getState().hasPreviousMessagesByConversationId[
        conversationId
      ]
    ).toBe(false);
  });

  test('loadConversations fetches from API and updates state', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    mocks.fetchConversations.mockResolvedValue({
      conversations: [
        {
          id: 'conv-1',
          title: 'Test Chat',
          created_at: '2026-01-17T10:00:00Z',
          last_activity_at: '2026-01-17T11:00:00Z',
        },
      ],
      total: 1,
      has_more: false,
    });

    await act(async () => {
      await result.current.loadConversations();
    });

    expect(useChatStore.getState().isLoading).toBe(false);
    expect(useChatStore.getState().conversations).toHaveLength(1);
    expect(useChatStore.getState().conversations[0]?.id).toBe('conv-1');
  });

  test('loadMessages extracts content from user message content_blocks', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    const conversationId = 'conv-1';

    // Mock API response with user and assistant messages
    mocks.fetchMessages.mockResolvedValue({
      messages: [
        {
          id: 'msg-1',
          role: 'user',
          content_blocks: [
            {
              type: 'text',
              text: 'Hello, how are you?',
            },
          ],
          created_at: '2026-01-17T10:00:00Z',
        },
        {
          id: 'msg-2',
          role: 'assistant',
          content_blocks: [
            {
              type: 'text',
              text: 'I am doing well, thank you!',
            },
          ],
          created_at: '2026-01-17T10:01:00Z',
        },
        {
          id: 'msg-3',
          role: 'user',
          content_blocks: [
            {
              type: 'text',
              text: 'Can you help me with recipes?',
            },
          ],
          created_at: '2026-01-17T10:02:00Z',
        },
      ],
      has_more: false,
    });

    await act(async () => {
      await result.current.loadMessages(conversationId);
    });

    const messages =
      useChatStore.getState().messagesByConversationId[conversationId];

    expect(useChatStore.getState().isLoading).toBe(false);
    expect(messages).toHaveLength(3);

    // Verify user messages have content extracted from content_blocks
    expect(messages?.[0]?.role).toBe('user');
    expect(messages?.[0]?.content).toBe('Hello, how are you?');
    expect(messages?.[0]?.blocks).toBeDefined();

    // Verify assistant messages have blocks but no content field
    expect(messages?.[1]?.role).toBe('assistant');
    expect(messages?.[1]?.content).toBeUndefined();
    expect(messages?.[1]?.blocks).toHaveLength(1);
    expect(messages?.[1]?.blocks?.[0]?.type).toBe('text');

    // Verify second user message
    expect(messages?.[2]?.role).toBe('user');
    expect(messages?.[2]?.content).toBe('Can you help me with recipes?');
    expect(messages?.[2]?.blocks).toBeDefined();
  });

  test('sendMessage creates a conversation if none exists and sends to API', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    // Mock streaming to immediately call onDone
    mocks.streamChatMessage.mockImplementation(
      async (_conversationId, _content, callbacks) => {
        // Simulate immediate completion
        callbacks.onDone?.();
      }
    );

    await act(async () => {
      await result.current.sendMessage('Hello');
    });

    const conversationId = useChatStore.getState().activeConversationId;
    expect(conversationId).not.toBeNull();
    expect(mocks.streamChatMessage).toHaveBeenCalledWith(
      expect.any(String),
      'Hello',
      expect.any(Object),
      expect.anything(),
      expect.objectContaining({
        requestId: 'store-req-id',
        featureName: 'assistant',
      }),
      expect.any(AbortSignal),
      true
    );

    // Should have user message and streaming assistant placeholder
    const messages =
      useChatStore.getState().messagesByConversationId[conversationId!];
    expect(messages).toHaveLength(2);
    expect(messages?.[0]?.role).toBe('user');
    expect(messages?.[0]?.content).toBe('Hello');
    expect(messages?.[1]?.role).toBe('assistant');
  });

  test('sendMessage ignores empty/whitespace input', async () => {
    const { result } = renderHook(() => useChatStore());

    await act(async () => {
      await result.current.sendMessage('   ');
    });

    expect(useChatStore.getState().conversations).toHaveLength(0);
  });

  test('keeps a stream isolated while switching conversations and reconciles only saved history', async () => {
    const mocks = await getMocks();
    let callbacks: ChatStreamCallbacks = {};
    let finishStream = () => {};
    mocks.streamChatMessage.mockImplementation(
      async (_id, _text, streamCallbacks: ChatStreamCallbacks) => {
        callbacks = streamCallbacks;
        await new Promise<void>((resolve) => {
          finishStream = resolve;
        });
      }
    );
    mocks.fetchMessages.mockResolvedValue({ messages: [], has_more: false });
    const now = new Date().toISOString();
    useChatStore.setState({
      conversations: [
        { id: 'a', title: 'A', createdAt: now, lastMessageAt: now },
        { id: 'b', title: 'B', createdAt: now, lastMessageAt: now },
      ],
      activeConversationId: 'a',
    });

    let request!: Promise<void>;
    act(() => {
      request = useChatStore.getState().sendMessage('Dinner ideas');
    });
    const signal = mocks.streamChatMessage.mock.calls[0][5] as AbortSignal;
    await act(async () => {
      await useChatStore.getState().switchConversation('b');
      callbacks.onStatus?.('thinking', 'Still thinking');
      callbacks.onDelta?.('Try soup', 'server-reply');
      callbacks.onToolStarted?.('search_recipes', {});
    });
    expect(signal.aborted).toBe(false);
    expect(useChatStore.getState().messagesByConversationId.b).toEqual([]);
    expect(useChatStore.getState().messagesByConversationId.a).toMatchObject([
      { role: 'user', content: 'Dinner ideas' },
      {
        id: 'server-reply',
        isStreaming: true,
        statusText: 'Searching recipes...',
      },
    ]);

    await act(async () => {
      await useChatStore.getState().switchConversation('a');
      await useChatStore.getState().switchConversation('b');
      callbacks.onBlocksAppend?.(
        [{ type: 'link', href: 'https://example.com', label: 'Recipe' }],
        'server-reply'
      );
      callbacks.onComplete?.('server-reply');
      callbacks.onDone?.();
      finishStream();
      await request;
      await useChatStore.getState().switchConversation('a');
    });
    expect(mocks.streamChatMessage).toHaveBeenCalledTimes(1);
    expect(useChatStore.getState().messagesByConversationId.a).toMatchObject([
      { role: 'user', content: 'Dinner ideas' },
      {
        id: 'server-reply',
        isStreaming: false,
        blocks: [{ type: 'text', text: 'Try soup' }, { type: 'link' }],
      },
    ]);
  });

  test('preserves a terminal failure while away despite a stale history response', async () => {
    const mocks = await getMocks();
    let callbacks: ChatStreamCallbacks = {};
    let finishStream = () => {};
    mocks.streamChatMessage.mockImplementation(
      async (_id, _text, streamCallbacks: ChatStreamCallbacks) => {
        callbacks = streamCallbacks;
        await new Promise<void>((resolve) => {
          finishStream = resolve;
        });
      }
    );
    mocks.fetchMessages.mockResolvedValue({ messages: [], has_more: false });
    const now = new Date().toISOString();
    useChatStore.setState({
      conversations: [
        { id: 'a', title: 'A', createdAt: now, lastMessageAt: now },
        { id: 'b', title: 'B', createdAt: now, lastMessageAt: now },
      ],
      activeConversationId: 'a',
    });
    let request!: Promise<void>;
    act(() => {
      request = useChatStore.getState().sendMessage('Hello');
      callbacks.onDelta?.('Partial answer', 'server-reply');
    });
    await act(async () => {
      await useChatStore.getState().switchConversation('b');
      callbacks.onError?.('stream_error', 'Connection failed');
      finishStream();
      await request;
      await useChatStore.getState().switchConversation('a');
    });
    expect(useChatStore.getState().isStreaming).toBe(false);
    expect(
      useChatStore.getState().messagesByConversationId.a?.[1]
    ).toMatchObject({
      isStreaming: false,
      streamError: 'Connection failed',
      blocks: [{ type: 'text', text: 'Partial answer' }],
    });
  });

  test('does not replace a recipe reply with history requested before streaming', async () => {
    const mocks = await getMocks();
    let resolveHistory!: (value: {
      messages: never[];
      has_more: boolean;
    }) => void;
    mocks.fetchMessages.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveHistory = resolve;
        })
    );
    let callbacks: ChatStreamCallbacks = {};
    let finishStream = () => {};
    mocks.streamChatMessage.mockImplementation(
      async (_id, _text, streamCallbacks: ChatStreamCallbacks) => {
        callbacks = streamCallbacks;
        await new Promise<void>((resolve) => {
          finishStream = resolve;
        });
      }
    );
    const now = new Date().toISOString();
    mocks.resumeRecipeConversation.mockResolvedValue({
      id: 'recipe-chat',
      title: 'Recipe chat',
      created_at: now,
      last_activity_at: now,
      recipe_context: {
        recipe_id: 'recipe',
        recipe_title: 'Soup',
        is_current: true,
      },
    });
    useChatStore.setState({
      conversations: [
        {
          id: 'recipe-chat',
          title: 'Recipe chat',
          createdAt: now,
          lastMessageAt: now,
          recipeContext: {
            recipeId: 'recipe',
            recipeTitle: 'Soup',
            isCurrent: true,
          },
        },
      ],
      activeConversationId: 'recipe-chat',
      messagesByConversationId: { 'recipe-chat': [] },
    });
    let history!: Promise<void>;
    let request!: Promise<void>;
    act(() => {
      history = useChatStore.getState().loadMessages('recipe-chat');
      request = useChatStore.getState().sendMessage('How spicy?');
      callbacks.onDelta?.('Mild', 'reply');
    });
    await act(async () => {
      await useChatStore.getState().resumeRecipeConversation('recipe');
      expect(mocks.fetchMessages).toHaveBeenCalledTimes(1);
      resolveHistory({ messages: [], has_more: false });
      await history;
      callbacks.onDone?.();
      finishStream();
      await request;
    });
    expect(
      useChatStore.getState().messagesByConversationId['recipe-chat']
    ).toMatchObject([
      { role: 'user', content: 'How spicy?' },
      { id: 'reply', blocks: [{ type: 'text', text: 'Mild' }] },
    ]);
  });

  test('reconciles saved history after cancellation and removes the pending lock', async () => {
    const mocks = await getMocks();
    let callbacks: ChatStreamCallbacks = {};
    let finishStream = () => {};
    mocks.streamChatMessage.mockImplementation(
      async (_id, _text, value: ChatStreamCallbacks) => {
        callbacks = value;
        await new Promise<void>((resolve) => {
          finishStream = resolve;
        });
      }
    );
    const now = new Date().toISOString();
    useChatStore.setState({
      conversations: [
        { id: 'a', title: 'A', createdAt: now, lastMessageAt: now },
      ],
      activeConversationId: 'a',
    });
    let request!: Promise<void>;
    act(() => {
      request = useChatStore.getState().sendMessage('Hello');
    });
    act(() => {
      callbacks.onDelta?.('Partial', 'reply');
      useChatStore.getState().cancelPendingAssistantReply();
      finishStream();
    });
    await act(async () => await request);
    mocks.fetchMessages.mockResolvedValue({
      messages: [
        {
          id: 'saved-user',
          role: 'user',
          content_blocks: [{ type: 'text', text: 'Hello' }],
          created_at: now,
        },
      ],
      has_more: false,
    });
    await act(async () => await useChatStore.getState().loadMessages('a'));
    expect(useChatStore.getState().messagesByConversationId.a).toMatchObject([
      { id: 'saved-user', content: 'Hello' },
      { id: 'reply', blocks: [{ type: 'text', text: 'Partial' }] },
    ]);
    expect(
      useChatStore.getState().pendingHistoryByConversationId
    ).not.toHaveProperty('a');
  });

  test('preserves a failure when history is stale and reconciles a saved assistant without losing the failure', async () => {
    const mocks = await getMocks();
    let callbacks: ChatStreamCallbacks = {};
    let finishStream = () => {};
    mocks.streamChatMessage.mockImplementation(
      async (_id, _text, value: ChatStreamCallbacks) => {
        callbacks = value;
        await new Promise<void>((resolve) => {
          finishStream = resolve;
        });
      }
    );
    const now = new Date().toISOString();
    useChatStore.setState({
      conversations: [
        { id: 'a', title: 'A', createdAt: now, lastMessageAt: now },
      ],
      activeConversationId: 'a',
    });
    let request!: Promise<void>;
    act(() => {
      request = useChatStore.getState().sendMessage('Hello');
      callbacks.onError?.('failed', 'Visible failure');
      finishStream();
    });
    await act(async () => await request);
    mocks.fetchMessages.mockResolvedValue({ messages: [], has_more: false });
    await act(async () => await useChatStore.getState().loadMessages('a'));
    expect(
      useChatStore.getState().messagesByConversationId.a[1].streamError
    ).toBe('Visible failure');
    mocks.fetchMessages.mockResolvedValue({
      messages: [
        {
          id: 'saved-user',
          role: 'user',
          content_blocks: [{ type: 'text', text: 'Hello' }],
          created_at: now,
        },
        {
          id: 'saved-reply',
          role: 'assistant',
          content_blocks: [],
          created_at: now,
        },
      ],
      has_more: false,
    });
    await act(async () => await useChatStore.getState().loadMessages('a'));
    expect(useChatStore.getState().messagesByConversationId.a[1]).toMatchObject(
      {
        id: 'saved-reply',
        streamError: 'Visible failure',
      }
    );
    expect(
      useChatStore.getState().pendingHistoryByConversationId
    ).not.toHaveProperty('a');
  });

  test('deleting a streaming conversation aborts it and prevents late callbacks from recreating it', async () => {
    const mocks = await getMocks();
    let callbacks: ChatStreamCallbacks = {};
    let finishStream = () => {};
    mocks.streamChatMessage.mockImplementation(
      async (_id, _text, value: ChatStreamCallbacks) => {
        callbacks = value;
        await new Promise<void>((resolve) => {
          finishStream = resolve;
        });
      }
    );
    mocks.deleteConversation.mockResolvedValue(undefined);
    mocks.fetchMessages.mockResolvedValue({ messages: [], has_more: false });
    const now = new Date().toISOString();
    useChatStore.setState({
      conversations: [
        { id: 'a', title: 'A', createdAt: now, lastMessageAt: now },
        { id: 'b', title: 'B', createdAt: now, lastMessageAt: now },
      ],
      activeConversationId: 'a',
    });
    let request!: Promise<void>;
    act(() => {
      request = useChatStore.getState().sendMessage('Hello');
    });
    const signal = mocks.streamChatMessage.mock.calls[0][5] as AbortSignal;
    await act(async () => {
      await useChatStore.getState().switchConversation('b');
      await useChatStore.getState().deleteConversation('a');
    });
    expect(signal.aborted).toBe(true);
    expect(useChatStore.getState().isStreaming).toBe(false);
    expect(
      useChatStore.getState().pendingHistoryByConversationId
    ).not.toHaveProperty('a');
    act(() => {
      callbacks.onDelta?.('Late', 'reply');
      callbacks.onDone?.();
      finishStream();
    });
    await act(async () => await request);
    expect(useChatStore.getState().messagesByConversationId).not.toHaveProperty(
      'a'
    );
  });

  test('a completed message finalizes even if done is never delivered', async () => {
    const mocks = await getMocks();
    let callbacks: ChatStreamCallbacks = {};
    mocks.streamChatMessage.mockImplementation(
      async (_id, _text, value: ChatStreamCallbacks) => {
        callbacks = value;
        callbacks.onDelta?.('Answer', 'reply');
        callbacks.onComplete?.('reply');
      }
    );
    await useChatStore.getState().createConversation('A');
    const id = useChatStore.getState().activeConversationId!;
    await useChatStore.getState().sendMessage('Hello');
    expect(useChatStore.getState().isStreaming).toBe(false);
    expect(
      useChatStore.getState().messagesByConversationId[id][1]
    ).toMatchObject({
      isStreaming: false,
      blocks: [{ type: 'text', text: 'Answer' }],
    });
    callbacks.onError?.('stream_closed', 'Late failure');
    expect(
      useChatStore.getState().messagesByConversationId[id][1].streamError
    ).toBeUndefined();
  });

  test('cancels the original stream after a server message ID arrives', async () => {
    const mocks = await getMocks();
    let callbacks: ChatStreamCallbacks = {};
    let finishStream = () => {};
    mocks.streamChatMessage.mockImplementation(
      async (_id, _text, streamCallbacks: ChatStreamCallbacks) => {
        callbacks = streamCallbacks;
        await new Promise<void>((resolve) => {
          finishStream = resolve;
        });
      }
    );
    await useChatStore.getState().createConversation('A');
    const id = useChatStore.getState().activeConversationId!;
    let request!: Promise<void>;
    act(() => {
      request = useChatStore.getState().sendMessage('Hello');
      callbacks.onDelta?.('Partial', 'server-reply');
      useChatStore.getState().cancelPendingAssistantReply();
      callbacks.onDelta?.(' ignored', 'server-reply');
      finishStream();
    });
    await act(async () => await request);
    expect(
      (mocks.streamChatMessage.mock.calls[0][5] as AbortSignal).aborted
    ).toBe(true);
    expect(
      useChatStore.getState().messagesByConversationId[id]?.[1]
    ).toMatchObject({
      id: 'server-reply',
      isStreaming: false,
      blocks: [{ type: 'text', text: 'Partial' }],
    });
    expect(mocks.streamChatMessage).toHaveBeenCalledTimes(1);
  });

  test('aborts an in-flight reply when the authenticated session ends', async () => {
    const mocks = await getMocks();
    let finishStream = () => {};
    mocks.streamChatMessage.mockImplementation(
      async () =>
        await new Promise<void>((resolve) => {
          finishStream = resolve;
        })
    );
    useAuthStore.setState({
      token: 'test-token',
      user: { id: 'test-user', username: 'test', email: 'test@example.com' },
    });
    await useChatStore.getState().createConversation('Chat');
    let request!: Promise<void>;
    act(() => {
      request = useChatStore.getState().sendMessage('Hello');
      useAuthStore.setState({ token: 'refreshed-token' });
    });
    const signal = mocks.streamChatMessage.mock.calls[0][5] as AbortSignal;
    expect(signal.aborted).toBe(false);
    act(() => {
      useAuthStore.setState({ token: null });
      finishStream();
    });
    await act(async () => await request);
    expect(signal.aborted).toBe(true);
    expect(useChatStore.getState().isStreaming).toBe(false);
  });

  test('cancelPendingAssistantReply aborts the stream and clears streaming state', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    // Mock streaming that doesn't immediately call callbacks (simulates in-flight stream)
    mocks.streamChatMessage.mockImplementation(async () => {
      // resolve without calling onDone so streaming state is preserved
    });

    await act(async () => {
      await result.current.createConversation('Chat');
      await result.current.sendMessage('Hello');
    });

    // The store sets _abortController and isStreaming=true before the stream starts.
    // Manually set isStreaming to simulate an ongoing stream (mock resolved without onDone).
    act(() => {
      useChatStore.setState({
        isStreaming: true,
      });
    });

    expect(useChatStore.getState().isStreaming).toBe(true);

    act(() => {
      result.current.cancelPendingAssistantReply();
    });

    expect(useChatStore.getState().isLoading).toBe(false);
    expect(useChatStore.getState().isStreaming).toBe(false);
  });

  test('sendMessage emits recipe_search_submitted when search tools start', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();
    const telemetry = await import('../../lib/telemetry');

    mocks.streamChatMessage.mockImplementation(
      async (_conversationId, _content, callbacks) => {
        callbacks.onToolStarted?.('search_recipes', {});
        callbacks.onDone?.();
      }
    );

    await act(async () => {
      await result.current.sendMessage('Find chicken recipes');
    });

    const emitSpy = telemetry.emitProductTelemetryEvent as ReturnType<
      typeof vi.fn
    >;
    expect(emitSpy).toHaveBeenCalledWith(
      'recipe_search_submitted',
      expect.any(Object),
      expect.objectContaining({
        tool_names: ['search_recipes'],
      })
    );
  });

  test.each([
    { status: 'success', errorCode: undefined, success: true },
    {
      status: 'error',
      errorCode: 'transient_database_error',
      success: false,
    },
  ])(
    'sendMessage records $status tool results accurately',
    async ({ status, errorCode, success }) => {
      const { result } = renderHook(() => useChatStore());
      const mocks = await getMocks();
      const telemetry = await import('../../lib/telemetry');

      mocks.streamChatMessage.mockImplementation(
        async (_conversationId, _content, callbacks) => {
          callbacks.onToolResult?.({
            tool_name: 'search_recipes',
            status,
            ...(errorCode ? { error_code: errorCode } : {}),
          });
          callbacks.onDone?.();
        }
      );

      await act(async () => {
        await result.current.sendMessage('Find recipes');
      });

      const emitSpy = telemetry.emitProductTelemetryEvent as ReturnType<
        typeof vi.fn
      >;
      expect(emitSpy).toHaveBeenCalledWith(
        'assistant_tool_completed',
        expect.any(Object),
        expect.objectContaining({
          success,
          error_type: errorCode,
          tool_names: ['search_recipes'],
          tool_count: 1,
        })
      );
    }
  );

  test('clearConversation clears messages for the given conversation', async () => {
    const { result } = renderHook(() => useChatStore());

    await act(async () => {
      await result.current.createConversation('Chat');
    });

    const conversationId = useChatStore.getState().activeConversationId!;

    // Add a message directly to state
    act(() => {
      useChatStore.setState({
        messagesByConversationId: {
          [conversationId]: [
            {
              id: 'msg-1',
              conversationId,
              role: 'user',
              content: 'Hello',
              createdAt: new Date().toISOString(),
            },
          ],
        },
      });
    });

    expect(
      useChatStore.getState().messagesByConversationId[conversationId]
    ).toHaveLength(1);

    act(() => {
      result.current.clearConversation(conversationId);
    });

    expect(
      useChatStore.getState().messagesByConversationId[conversationId]
    ).toEqual([]);
  });

  test('acceptAction calls API', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    mocks.acceptAction.mockResolvedValue({
      success: true,
      action_id: 'action-1',
      status: 'accepted',
    });

    await act(async () => {
      await result.current.acceptAction('action-1');
    });

    expect(mocks.acceptAction).toHaveBeenCalledWith('action-1');
  });

  test('cancelAction calls API', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    mocks.cancelAction.mockResolvedValue({
      success: true,
      action_id: 'action-1',
      status: 'canceled',
    });

    await act(async () => {
      await result.current.cancelAction('action-1');
    });

    expect(mocks.cancelAction).toHaveBeenCalledWith('action-1');
  });

  test('deleteConversation removes conversation from state', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    // Create two conversations
    await act(async () => {
      await result.current.createConversation('Chat 1');
    });
    const conv1Id = result.current.conversations[0]!.id;

    await act(async () => {
      await result.current.createConversation('Chat 2');
    });
    const conv2Id = result.current.conversations[0]!.id;

    // Conversations are added to beginning, so order is [Chat 2, Chat 1]
    expect(result.current.conversations).toHaveLength(2);
    expect(result.current.conversations[0]!.id).toBe(conv2Id);
    expect(result.current.conversations[1]!.id).toBe(conv1Id);

    // Mock successful API deletion
    mocks.deleteConversation.mockResolvedValue(undefined);

    // Delete the first conversation (Chat 1)
    await act(async () => {
      await result.current.deleteConversation(conv1Id);
    });

    // Verify conversation was removed
    expect(result.current.conversations).toHaveLength(1);
    expect(result.current.conversations[0]!.id).toBe(conv2Id);
    expect(result.current.messagesByConversationId[conv1Id]).toBeUndefined();
    expect(mocks.deleteConversation).toHaveBeenCalledWith(conv1Id);
  });

  test('deleteConversation switches to another conversation when deleting active one', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    // Create two conversations
    await act(async () => {
      await result.current.createConversation('Chat 1');
    });
    const conv1Id = result.current.conversations[0]!.id;

    await act(async () => {
      await result.current.createConversation('Chat 2');
    });
    const conv2Id = result.current.conversations[0]!.id;

    // Conversations are added to beginning, so order is [Chat 2, Chat 1]
    // Chat 2 is the active one after creation
    expect(result.current.activeConversationId).toBe(conv2Id);

    // Mock successful API deletion
    mocks.deleteConversation.mockResolvedValue(undefined);

    // Delete the active conversation (Chat 2)
    await act(async () => {
      await result.current.deleteConversation(conv2Id);
    });

    // Should switch to the remaining conversation (Chat 1)
    expect(result.current.activeConversationId).toBe(conv1Id);
  });

  test('deleteConversation activates the server-promoted recipe conversation', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    act(() => {
      useChatStore.setState({
        conversations: [
          {
            id: 'recipe-current',
            title: 'Current',
            createdAt: '2026-09-29T10:00:00Z',
            lastMessageAt: '2026-09-29T10:00:00Z',
            recipeContext: {
              recipeId: 'recipe-1',
              recipeTitle: 'Pasta',
              isCurrent: true,
            },
          },
          {
            id: 'recipe-older',
            title: 'Older',
            createdAt: '2026-09-28T10:00:00Z',
            lastMessageAt: '2026-09-28T10:00:00Z',
            recipeContext: {
              recipeId: 'recipe-1',
              recipeTitle: 'Pasta',
              isCurrent: false,
            },
          },
          {
            id: 'general',
            title: 'General',
            createdAt: '2026-09-27T10:00:00Z',
            lastMessageAt: '2026-09-27T10:00:00Z',
          },
        ],
        activeConversationId: 'recipe-current',
        activeGeneralConversationId: 'general',
        activeRecipeConversationIds: {
          'recipe-1': 'recipe-current',
        },
        messagesByConversationId: {
          'recipe-current': [],
          'recipe-older': [],
        },
      });
    });
    mocks.deleteConversation.mockResolvedValue(undefined);
    mocks.resumeRecipeConversation.mockResolvedValue({
      id: 'recipe-older',
      title: 'Older',
      created_at: '2026-09-28T10:00:00Z',
      last_activity_at: '2026-09-28T10:00:00Z',
      recipe_context: {
        recipe_id: 'recipe-1',
        recipe_title: 'Pasta',
        is_current: true,
      },
    });
    mocks.fetchConversations.mockResolvedValue({
      conversations: [
        {
          id: 'recipe-older',
          title: 'Older',
          created_at: '2026-09-28T10:00:00Z',
          last_activity_at: '2026-09-28T10:00:00Z',
          recipe_context: {
            recipe_id: 'recipe-1',
            recipe_title: 'Pasta',
            is_current: true,
          },
        },
        {
          id: 'general',
          title: 'General',
          created_at: '2026-09-27T10:00:00Z',
          last_activity_at: '2026-09-27T10:00:00Z',
          recipe_context: null,
        },
      ],
      total: 2,
      has_more: false,
    });
    mocks.fetchMessages.mockResolvedValue({ messages: [], has_more: false });

    await act(async () => {
      await result.current.deleteConversation('recipe-current');
    });

    expect(result.current.activeConversationId).toBe('recipe-older');
    expect(result.current.activeRecipeConversationIds).toEqual({
      'recipe-1': 'recipe-older',
    });
    expect(result.current.activeGeneralConversationId).toBe('general');
    expect(
      result.current.messagesByConversationId['recipe-current']
    ).toBeUndefined();
    expect(mocks.fetchMessages).toHaveBeenCalledWith('recipe-older', 200);
  });

  test('does not reintroduce a deleted streaming recipe through preservation state', async () => {
    const mocks = await getMocks();
    const createdAt = '2026-01-01T00:00:00Z';
    const controller = new AbortController();
    useChatStore.setState({
      conversations: [
        {
          id: 'old',
          title: 'Soup',
          createdAt,
          lastMessageAt: createdAt,
          recipeContext: {
            recipeId: 'recipe',
            recipeTitle: 'Soup',
            isCurrent: true,
          },
        },
      ],
      activeConversationId: 'old',
      activeRecipeConversationIds: { recipe: 'old' },
      confirmedRecipeConversationIds: { recipe: 'old' },
      streamingConversationId: 'old',
      streamingMessageId: 'reply',
      isStreaming: true,
      _abortController: controller,
      messagesByConversationId: {
        old: [
          {
            id: 'user',
            conversationId: 'old',
            role: 'user',
            content: 'hello',
            createdAt,
          },
          {
            id: 'reply',
            conversationId: 'old',
            role: 'assistant',
            blocks: [],
            createdAt,
            isStreaming: true,
          },
        ],
      },
    });
    mocks.deleteConversation.mockResolvedValue(undefined);
    mocks.resumeRecipeConversation.mockResolvedValue({
      id: 'replacement',
      title: 'Soup',
      created_at: createdAt,
      last_activity_at: createdAt,
      recipe_context: {
        recipe_id: 'recipe',
        recipe_title: 'Soup',
        is_current: true,
      },
    });
    mocks.fetchConversations.mockResolvedValue({ conversations: [] });
    mocks.fetchMessages.mockResolvedValue({ messages: [], has_more: false });
    await useChatStore.getState().deleteConversation('old');
    const state = useChatStore.getState();
    expect(controller.signal.aborted).toBe(true);
    expect(state.conversations.map((conversation) => conversation.id)).toEqual([
      'replacement',
    ]);
    expect(state.pendingHistoryByConversationId.old).toBeUndefined();
    expect(state.terminalHistoryByConversationId.old).toBeUndefined();
  });

  test('deleteConversation preserves the active recipe when deleting its history', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    act(() => {
      useChatStore.setState({
        conversations: [
          {
            id: 'recipe-current',
            title: 'Current',
            createdAt: '2026-09-29T10:00:00Z',
            lastMessageAt: '2026-09-29T10:00:00Z',
            recipeContext: {
              recipeId: 'recipe-1',
              recipeTitle: 'Pasta',
              isCurrent: true,
            },
          },
          {
            id: 'recipe-history',
            title: 'History',
            createdAt: '2026-09-28T10:00:00Z',
            lastMessageAt: '2026-09-28T10:00:00Z',
            recipeContext: {
              recipeId: 'recipe-1',
              recipeTitle: 'Pasta',
              isCurrent: false,
            },
          },
        ],
        activeConversationId: 'recipe-current',
        activeRecipeConversationIds: {
          'recipe-1': 'recipe-current',
        },
      });
    });
    mocks.deleteConversation.mockResolvedValue(undefined);
    mocks.fetchConversations.mockResolvedValue({
      conversations: [
        {
          id: 'recipe-current',
          title: 'Current',
          created_at: '2026-09-29T10:00:00Z',
          last_activity_at: '2026-09-29T10:00:00Z',
          recipe_context: {
            recipe_id: 'recipe-1',
            recipe_title: 'Pasta',
            is_current: true,
          },
        },
      ],
      total: 1,
      has_more: false,
    });

    await act(async () => {
      await result.current.deleteConversation('recipe-history');
    });

    expect(result.current.activeConversationId).toBe('recipe-current');
    expect(result.current.activeRecipeConversationIds).toEqual({
      'recipe-1': 'recipe-current',
    });
    expect(mocks.fetchMessages).not.toHaveBeenCalled();
  });

  test('deleteConversation creates a contextual replacement for the last recipe thread', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    act(() => {
      useChatStore.setState({
        conversations: [
          {
            id: 'recipe-current',
            title: 'Current',
            createdAt: '2026-09-29T10:00:00Z',
            lastMessageAt: '2026-09-29T10:00:00Z',
            recipeContext: {
              recipeId: 'recipe-1',
              recipeTitle: 'Pasta',
              isCurrent: true,
            },
          },
        ],
        activeConversationId: 'recipe-current',
        activeRecipeConversationIds: {
          'recipe-1': 'recipe-current',
        },
      });
    });
    mocks.deleteConversation.mockResolvedValue(undefined);
    mocks.fetchConversations.mockResolvedValue({
      conversations: [],
      total: 0,
      has_more: false,
    });
    mocks.resumeRecipeConversation.mockResolvedValue({
      id: 'recipe-replacement',
      title: null,
      created_at: '2026-09-29T11:00:00Z',
      last_activity_at: '2026-09-29T11:00:00Z',
      recipe_context: {
        recipe_id: 'recipe-1',
        recipe_title: 'Pasta',
        is_current: true,
      },
    });

    await act(async () => {
      await result.current.deleteConversation('recipe-current');
    });

    expect(mocks.resumeRecipeConversation).toHaveBeenCalledWith('recipe-1');
    expect(mocks.createRecipeConversation).not.toHaveBeenCalled();
    expect(result.current.activeConversationId).toBe('recipe-replacement');
    expect(result.current.activeRecipeConversationIds).toEqual({
      'recipe-1': 'recipe-replacement',
    });
    expect(result.current.conversations[0]?.recipeContext?.recipeId).toBe(
      'recipe-1'
    );
  });

  test('deleteConversation fails closed when contextual reconciliation cannot reload', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    act(() => {
      useChatStore.setState({
        conversations: [
          {
            id: 'recipe-current',
            title: 'Current',
            createdAt: '2026-09-29T10:00:00Z',
            lastMessageAt: '2026-09-29T10:00:00Z',
            recipeContext: {
              recipeId: 'recipe-1',
              recipeTitle: 'Pasta',
              isCurrent: true,
            },
          },
        ],
        activeConversationId: 'recipe-current',
        activeRecipeConversationIds: {
          'recipe-1': 'recipe-current',
        },
        messagesByConversationId: {
          'recipe-current': [
            {
              id: 'private',
              conversationId: 'recipe-current',
              role: 'user',
              content: 'Private',
              createdAt: '2026-09-29T10:00:00Z',
            },
          ],
        },
        hasPreviousMessagesByConversationId: { 'recipe-current': true },
        oldestServerMessageIdByConversationId: { 'recipe-current': 'private' },
      });
    });
    mocks.deleteConversation.mockResolvedValue(undefined);
    mocks.fetchConversations.mockRejectedValue(new Error('reload failed'));

    await act(async () => {
      await result.current.deleteConversation('recipe-current');
    });

    expect(result.current.activeConversationId).toBeNull();
    expect(result.current.activeRecipeConversationIds).toEqual({});
    expect(result.current.conversations).toEqual([]);
    expect(
      result.current.messagesByConversationId['recipe-current']
    ).toBeUndefined();
    expect(
      result.current.hasPreviousMessagesByConversationId['recipe-current']
    ).toBeUndefined();
    expect(
      result.current.oldestServerMessageIdByConversationId['recipe-current']
    ).toBeUndefined();
    expect(result.current.error).toBe(
      'The conversation was deleted, but recipe conversations could not be refreshed. Return to the recipe and try again.'
    );
  });

  test('deleteConversation creates new conversation when deleting the last one', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    // Create one conversation
    await act(async () => {
      await result.current.createConversation('Last Chat');
    });
    const convId = result.current.conversations[0]!.id;

    expect(result.current.conversations).toHaveLength(1);

    // Mock successful API deletion
    mocks.deleteConversation.mockResolvedValue(undefined);

    // Delete the only conversation
    await act(async () => {
      await result.current.deleteConversation(convId);
    });

    // Should have created a new conversation automatically
    expect(result.current.conversations).toHaveLength(1);
    expect(result.current.conversations[0]!.id).not.toBe(convId);
    // Title should be a formatted date string instead of 'Chat with Nibble'
    expect(result.current.conversations[0]!.title).toMatch(
      /^\w{3} \d{1,2}, \d{4}, \d{1,2}:\d{2} (AM|PM)$/
    );
  });

  test('deleteConversation handles API errors', async () => {
    const { result } = renderHook(() => useChatStore());
    const mocks = await getMocks();

    // Create a conversation
    await act(async () => {
      await result.current.createConversation('Chat 1');
    });
    const convId = result.current.conversations[0]!.id;

    // Mock API error
    mocks.deleteConversation.mockRejectedValue(new Error('API error'));

    // Try to delete conversation
    await act(async () => {
      try {
        await result.current.deleteConversation(convId);
      } catch (e) {
        // Expected to throw
      }
    });

    // Conversation should still be there since deletion failed
    expect(result.current.conversations).toHaveLength(1);
    expect(result.current.conversations[0]!.id).toBe(convId);
    expect(result.current.error).toBe('Failed to delete conversation');
  });
});

describe('formatToolName', () => {
  test('returns friendly name for known tool', async () => {
    const { formatToolName } = await import('../useChatStore');

    expect(formatToolName('search_recipes')).toBe('Searching recipes...');
    expect(formatToolName('get_meal_plan_history')).toBe(
      'Analyzing meal history...'
    );
    expect(formatToolName('get_daily_weather')).toBe('Checking forecast...');
    expect(formatToolName('web_search')).toBe('Searching the web...');
    expect(formatToolName('fetch_url_as_markdown')).toBe('Reading web page...');
    expect(formatToolName('suggest_recipe')).toBe('Creating recipe draft...');
    expect(formatToolName('propose_meal_for_day')).toBe('Proposing meal...');
    expect(formatToolName('update_user_memory')).toBe('Updating memory...');
    expect(formatToolName('final_result')).toBe('Finalizing response...');
  });

  test('returns fallback for unknown tool', async () => {
    const { formatToolName } = await import('../useChatStore');

    expect(formatToolName('unknown_tool')).toBe('Using unknown_tool...');
    expect(formatToolName('custom_action')).toBe('Using custom_action...');
  });
});
