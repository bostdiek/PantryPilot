import { beforeEach, describe, expect, it, vi } from 'vitest';

// Mock logger
vi.mock('../../../lib/logger', () => ({
  logger: {
    error: vi.fn(),
    warn: vi.fn(),
    info: vi.fn(),
    debug: vi.fn(),
  },
}));

// Mock api client
vi.mock('../../client', () => ({
  apiClient: { request: vi.fn() },
  getApiBaseUrl: () => 'http://api',
}));

// Control auth token in tests
let tokenValue: string | null = 'test-token';
let logoutMock = vi.fn();
vi.mock('../../../stores/useAuthStore', () => ({
  useAuthStore: {
    getState: () => ({ token: tokenValue, logout: logoutMock }),
  },
}));

import { createProductTelemetryRequestMetadata } from '../../../lib/telemetry';
import { ApiErrorImpl } from '../../../types/api';
import {
  acceptAction,
  cancelAction,
  createRecipeConversation,
  deleteConversation,
  fetchConversations,
  fetchMessages,
  resumeRecipeConversation,
  selectRecipeConversation,
  streamChatMessage,
} from '../chat';

describe('chat API endpoints', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    tokenValue = 'test-token';
    logoutMock = vi.fn();
  });

  // ---------------------------------------------------------------------------
  // streamChatMessage
  // ---------------------------------------------------------------------------

  describe('streamChatMessage', () => {
    it('authorizes new conversations before sending the stream', async () => {
      const callbacks = { onDone: vi.fn() };
      const chunk = new TextEncoder().encode(
        'data: {"event":"done","conversation_id":"conv-123","data":{}}\n\n'
      );
      global.fetch = vi
        .fn()
        .mockResolvedValueOnce({
          ok: true,
          json: async () => ({ creation_authorization: 'lease' }),
        })
        .mockResolvedValueOnce({
          ok: true,
          body: {
            getReader: () => ({
              read: async () => ({ value: chunk, done: false }),
              cancel: vi.fn(),
            }),
          },
        });

      await streamChatMessage(
        'conv-123',
        'Hello',
        callbacks,
        undefined,
        undefined,
        undefined,
        true
      );

      expect(global.fetch).toHaveBeenNthCalledWith(
        1,
        'http://api/api/v1/chat/conversations/conv-123/creation-authorization',
        expect.objectContaining({ method: 'POST' })
      );
      const request = (global.fetch as ReturnType<typeof vi.fn>).mock
        .calls[1][1];
      expect(JSON.parse(request.body).creation_authorization).toBe('lease');
      expect(callbacks.onDone).toHaveBeenCalled();
    });

    it('does not send a stream when cancelled while authorization is pending', async () => {
      const controller = new AbortController();
      global.fetch = vi.fn().mockImplementationOnce(async () => ({
        ok: true,
        json: async () => {
          controller.abort();
          return { creation_authorization: 'lease' };
        },
      }));

      await streamChatMessage(
        'conv-123',
        'Hello',
        {},
        undefined,
        undefined,
        controller.signal,
        true
      );
      expect(global.fetch).toHaveBeenCalledTimes(1);
    });

    it('sends POST to correct endpoint for new conversation', async () => {
      const callbacks = {
        onDone: vi.fn(),
      };

      // Prepare a fake reader that returns one done event
      const encoder = new TextEncoder();
      const doneEvent = {
        event: 'done',
        conversation_id: 'conv-123',
        message_id: null,
        data: {},
      };
      const sse = 'data: ' + JSON.stringify(doneEvent) + '\n\n';
      const chunk = encoder.encode(sse);

      let readCalls = 0;
      const reader = {
        read: async () => {
          readCalls += 1;
          if (readCalls === 1) return { value: chunk, done: false };
          return { value: undefined, done: true };
        },
        cancel: vi.fn(),
      };

      const fakeBody = { getReader: () => reader };

      global.fetch = vi
        .fn()
        .mockResolvedValueOnce({ ok: true, body: fakeBody });

      await streamChatMessage(null, 'Hello', callbacks);

      expect(global.fetch).toHaveBeenCalledWith(
        'http://api/api/v1/chat/stream',
        expect.objectContaining({
          method: 'POST',
          headers: expect.objectContaining({
            'Content-Type': 'application/json',
            Authorization: 'Bearer test-token',
          }),
        })
      );
      // Verify the body contains the expected content
      const callArgs = (global.fetch as ReturnType<typeof vi.fn>).mock
        .calls[0][1];
      const body = JSON.parse(callArgs.body);
      expect(body.content).toBe('Hello');
      expect(body.client_context).toBeDefined();
      expect(body.client_context.user_timezone).toBeDefined();
      expect(body.client_context.current_datetime).toBeDefined();
      expect(body).not.toHaveProperty('recipe_context');
      expect(body.client_context).not.toHaveProperty('recipe');
      expect(body.client_context).not.toHaveProperty('recipe_content');
      expect(callbacks.onDone).toHaveBeenCalled();
    });

    it('includes correlation header when telemetry metadata is provided', async () => {
      const callbacks = {
        onDone: vi.fn(),
      };

      const telemetryMetadata = createProductTelemetryRequestMetadata({
        featureName: 'assistant',
        requestId: 'telemetry-req-1',
      });

      const encoder = new TextEncoder();
      const doneEvent = {
        event: 'done',
        conversation_id: 'conv-123',
        message_id: null,
        data: {},
      };
      const chunk = encoder.encode(`data: ${JSON.stringify(doneEvent)}\n\n`);

      let readCalls = 0;
      const reader = {
        read: async () => {
          readCalls += 1;
          if (readCalls === 1) return { value: chunk, done: false };
          return { value: undefined, done: true };
        },
        cancel: vi.fn(),
      };

      global.fetch = vi
        .fn()
        .mockResolvedValueOnce({ ok: true, body: { getReader: () => reader } });

      await streamChatMessage(
        null,
        'Hello',
        callbacks,
        undefined,
        telemetryMetadata
      );

      expect(global.fetch).toHaveBeenCalledWith(
        'http://api/api/v1/chat/stream',
        expect.objectContaining({
          headers: expect.objectContaining({
            'X-Correlation-ID': 'telemetry-req-1',
          }),
        })
      );
    });

    it('sends POST to correct endpoint for existing conversation', async () => {
      const callbacks = { onDone: vi.fn() };

      const encoder = new TextEncoder();
      const doneEvent = {
        event: 'done',
        conversation_id: 'conv-456',
        message_id: null,
        data: {},
      };
      const sse = 'data: ' + JSON.stringify(doneEvent) + '\n\n';
      const chunk = encoder.encode(sse);

      let readCalls = 0;
      const reader = {
        read: async () => {
          readCalls += 1;
          if (readCalls === 1) return { value: chunk, done: false };
          return { value: undefined, done: true };
        },
        cancel: vi.fn(),
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        body: { getReader: () => reader },
      });

      await streamChatMessage('conv-456', 'Hello', callbacks);

      expect(global.fetch).toHaveBeenCalledWith(
        'http://api/api/v1/chat/conversations/conv-456/messages/stream',
        expect.anything()
      );
    });

    it('includes X-Correlation-ID header when telemetry metadata is provided', async () => {
      const callbacks = { onDone: vi.fn() };
      const telemetryMetadata = createProductTelemetryRequestMetadata({
        featureName: 'assistant',
        requestId: 'corr-123',
      });

      const encoder = new TextEncoder();
      const doneEvent = {
        event: 'done',
        conversation_id: 'conv-456',
        message_id: null,
        data: {},
      };
      const chunk = encoder.encode(`data: ${JSON.stringify(doneEvent)}\n\n`);

      let readCalls = 0;
      const reader = {
        read: async () => {
          readCalls += 1;
          if (readCalls === 1) return { value: chunk, done: false };
          return { value: undefined, done: true };
        },
        cancel: vi.fn(),
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        body: { getReader: () => reader },
      });

      await streamChatMessage(
        'conv-456',
        'Hello',
        callbacks,
        undefined,
        telemetryMetadata
      );

      expect(global.fetch).toHaveBeenCalledWith(
        'http://api/api/v1/chat/conversations/conv-456/messages/stream',
        expect.objectContaining({
          headers: expect.objectContaining({
            'X-Correlation-ID': 'corr-123',
          }),
        })
      );
    });

    it('calls onStatus callback for status events', async () => {
      const callbacks = {
        onStatus: vi.fn(),
        onDone: vi.fn(),
      };

      const encoder = new TextEncoder();
      const statusEvent = {
        event: 'status',
        conversation_id: 'conv-123',
        message_id: 'msg-123',
        data: { status: 'thinking', detail: 'Processing your request' },
      };
      const doneEvent = {
        event: 'done',
        conversation_id: 'conv-123',
        message_id: null,
        data: {},
      };
      const sse =
        'data: ' +
        JSON.stringify(statusEvent) +
        '\n\n' +
        'data: ' +
        JSON.stringify(doneEvent) +
        '\n\n';
      const chunk = encoder.encode(sse);

      let readCalls = 0;
      const reader = {
        read: async () => {
          readCalls += 1;
          if (readCalls === 1) return { value: chunk, done: false };
          return { value: undefined, done: true };
        },
        cancel: vi.fn(),
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        body: { getReader: () => reader },
      });

      await streamChatMessage(null, 'Hello', callbacks);

      expect(callbacks.onStatus).toHaveBeenCalledWith(
        'thinking',
        'Processing your request',
        'msg-123'
      );
    });

    it('calls onDelta callback for message.delta events', async () => {
      const callbacks = {
        onDelta: vi.fn(),
        onDone: vi.fn(),
      };

      const encoder = new TextEncoder();
      const deltaEvent = {
        event: 'message.delta',
        conversation_id: 'conv-123',
        message_id: 'msg-123',
        data: { delta: 'Hello ' },
      };
      const doneEvent = {
        event: 'done',
        conversation_id: 'conv-123',
        message_id: null,
        data: {},
      };
      const sse =
        'data: ' +
        JSON.stringify(deltaEvent) +
        '\n\n' +
        'data: ' +
        JSON.stringify(doneEvent) +
        '\n\n';
      const chunk = encoder.encode(sse);

      let readCalls = 0;
      const reader = {
        read: async () => {
          readCalls += 1;
          if (readCalls === 1) return { value: chunk, done: false };
          return { value: undefined, done: true };
        },
        cancel: vi.fn(),
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        body: { getReader: () => reader },
      });

      await streamChatMessage(null, 'Hello', callbacks);

      expect(callbacks.onDelta).toHaveBeenCalledWith('Hello ', 'msg-123');
    });

    it('calls onBlocksAppend callback for blocks.append events', async () => {
      const callbacks = {
        onBlocksAppend: vi.fn(),
        onDone: vi.fn(),
      };

      const blocks = [{ type: 'text', text: 'Hello world!' }];
      const encoder = new TextEncoder();
      const blocksEvent = {
        event: 'blocks.append',
        conversation_id: 'conv-123',
        message_id: 'msg-123',
        data: { blocks },
      };
      const doneEvent = {
        event: 'done',
        conversation_id: 'conv-123',
        message_id: null,
        data: {},
      };
      const sse =
        'data: ' +
        JSON.stringify(blocksEvent) +
        '\n\n' +
        'data: ' +
        JSON.stringify(doneEvent) +
        '\n\n';
      const chunk = encoder.encode(sse);

      let readCalls = 0;
      const reader = {
        read: async () => {
          readCalls += 1;
          if (readCalls === 1) return { value: chunk, done: false };
          return { value: undefined, done: true };
        },
        cancel: vi.fn(),
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        body: { getReader: () => reader },
      });

      await streamChatMessage(null, 'Hello', callbacks);

      expect(callbacks.onBlocksAppend).toHaveBeenCalledWith(blocks, 'msg-123');
    });

    it('calls onComplete callback for message.complete events', async () => {
      const callbacks = {
        onComplete: vi.fn(),
        onDone: vi.fn(),
      };

      const encoder = new TextEncoder();
      const completeEvent = {
        event: 'message.complete',
        conversation_id: 'conv-123',
        message_id: 'msg-123',
        data: {},
      };
      const doneEvent = {
        event: 'done',
        conversation_id: 'conv-123',
        message_id: null,
        data: {},
      };
      const sse =
        'data: ' +
        JSON.stringify(completeEvent) +
        '\n\n' +
        'data: ' +
        JSON.stringify(doneEvent) +
        '\n\n';
      const chunk = encoder.encode(sse);

      let readCalls = 0;
      const reader = {
        read: async () => {
          readCalls += 1;
          if (readCalls === 1) return { value: chunk, done: false };
          return { value: undefined, done: true };
        },
        cancel: vi.fn(),
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        body: { getReader: () => reader },
      });

      await streamChatMessage(null, 'Hello', callbacks);

      expect(callbacks.onComplete).toHaveBeenCalledWith('msg-123');
    });

    it('calls onError callback for error events from SSE', async () => {
      const callbacks = {
        onError: vi.fn(),
      };

      const encoder = new TextEncoder();
      const errorEvent = {
        event: 'error',
        conversation_id: 'conv-123',
        message_id: 'msg-123',
        data: { error_code: 'rate_limit', detail: 'Too many requests' },
      };
      const sse = 'data: ' + JSON.stringify(errorEvent) + '\n\n';
      const chunk = encoder.encode(sse);

      let readCalls = 0;
      const reader = {
        read: async () => {
          readCalls += 1;
          if (readCalls === 1) return { value: chunk, done: false };
          return { value: undefined, done: true };
        },
        cancel: vi.fn(),
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        body: { getReader: () => reader },
      });

      await streamChatMessage(null, 'Hello', callbacks);

      expect(callbacks.onError).toHaveBeenCalledWith(
        'rate_limit',
        'Too many requests',
        'msg-123'
      );
    });

    it('calls onToolStarted callback for tool.started events', async () => {
      const callbacks = {
        onToolStarted: vi.fn(),
        onDone: vi.fn(),
      };

      const encoder = new TextEncoder();
      const toolEvent = {
        event: 'tool.started',
        conversation_id: 'conv-123',
        message_id: 'msg-123',
        data: { tool_name: 'search_recipes', query: 'pasta' },
      };
      const doneEvent = {
        event: 'done',
        conversation_id: 'conv-123',
        message_id: null,
        data: {},
      };
      const sse =
        'data: ' +
        JSON.stringify(toolEvent) +
        '\n\n' +
        'data: ' +
        JSON.stringify(doneEvent) +
        '\n\n';
      const chunk = encoder.encode(sse);

      let readCalls = 0;
      const reader = {
        read: async () => {
          readCalls += 1;
          if (readCalls === 1) return { value: chunk, done: false };
          return { value: undefined, done: true };
        },
        cancel: vi.fn(),
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        body: { getReader: () => reader },
      });

      await streamChatMessage(null, 'Hello', callbacks);

      expect(callbacks.onToolStarted).toHaveBeenCalledWith('search_recipes', {
        tool_name: 'search_recipes',
        query: 'pasta',
      });
    });

    it('calls onToolProposed callback for tool.proposed events', async () => {
      const callbacks = {
        onToolProposed: vi.fn(),
        onDone: vi.fn(),
      };

      const encoder = new TextEncoder();
      const proposedEvent = {
        event: 'tool.proposed',
        conversation_id: 'conv-123',
        message_id: 'msg-123',
        data: { proposal_id: 'prop-123', action: 'add_to_meal_plan' },
      };
      const doneEvent = {
        event: 'done',
        conversation_id: 'conv-123',
        message_id: null,
        data: {},
      };
      const sse =
        'data: ' +
        JSON.stringify(proposedEvent) +
        '\n\n' +
        'data: ' +
        JSON.stringify(doneEvent) +
        '\n\n';
      const chunk = encoder.encode(sse);

      let readCalls = 0;
      const reader = {
        read: async () => {
          readCalls += 1;
          if (readCalls === 1) return { value: chunk, done: false };
          return { value: undefined, done: true };
        },
        cancel: vi.fn(),
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        body: { getReader: () => reader },
      });

      await streamChatMessage(null, 'Hello', callbacks);

      expect(callbacks.onToolProposed).toHaveBeenCalledWith('prop-123', {
        proposal_id: 'prop-123',
        action: 'add_to_meal_plan',
      });
    });

    it('handles HTTP error response', async () => {
      const callbacks = {
        onError: vi.fn(),
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: false,
        status: 401,
        statusText: 'Unauthorized',
        text: vi
          .fn()
          .mockResolvedValue(JSON.stringify({ detail: 'Invalid token' })),
      });

      await streamChatMessage(null, 'Hello', callbacks);

      expect(callbacks.onError).toHaveBeenCalledWith(
        'http_error',
        'Invalid token'
      );
    });

    it('handles no response body', async () => {
      const callbacks = {
        onError: vi.fn(),
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        body: null,
      });

      await streamChatMessage(null, 'Hello', callbacks);

      expect(callbacks.onError).toHaveBeenCalledWith(
        'no_body',
        'No response body'
      );
    });

    it('does not call onError for AbortError', async () => {
      const callbacks = {
        onError: vi.fn(),
      };

      const abortErr = new Error('aborted');
      abortErr.name = 'AbortError';
      global.fetch = vi.fn().mockRejectedValueOnce(abortErr);

      await streamChatMessage(null, 'Hello', callbacks);

      expect(callbacks.onError).not.toHaveBeenCalled();
    });

    it('calls onError for stream errors', async () => {
      const callbacks = {
        onError: vi.fn(),
      };

      global.fetch = vi.fn().mockRejectedValueOnce(new Error('Network error'));

      await streamChatMessage(null, 'Hello', callbacks);

      expect(callbacks.onError).toHaveBeenCalledWith(
        'stream_error',
        'Network error'
      );
    });

    it('calls onError with stream_closed when stream ends without terminal event', async () => {
      const callbacks = {
        onError: vi.fn(),
        onDelta: vi.fn(),
      };

      const encoder = new TextEncoder();
      const deltaEvent = {
        event: 'message.delta',
        conversation_id: 'conv-123',
        message_id: 'msg-123',
        data: { delta: 'partial' },
      };
      const chunk = encoder.encode(
        'data: ' + JSON.stringify(deltaEvent) + '\n\n'
      );

      let readCalls = 0;
      const reader = {
        read: async () => {
          readCalls += 1;
          if (readCalls === 1) return { value: chunk, done: false };
          // Stream ends without done/error event
          return { value: undefined, done: true };
        },
        cancel: vi.fn(),
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        body: { getReader: () => reader },
      });

      await streamChatMessage(null, 'Hello', callbacks);

      expect(callbacks.onDelta).toHaveBeenCalledWith('partial', 'msg-123');
      expect(callbacks.onError).toHaveBeenCalledWith(
        'stream_closed',
        'The assistant connection closed unexpectedly. Please try again.'
      );
    });

    it('does not call onError with stream_closed when terminal event was received', async () => {
      const callbacks = {
        onError: vi.fn(),
        onDone: vi.fn(),
      };

      const encoder = new TextEncoder();
      const doneEvent = {
        event: 'done',
        conversation_id: 'conv-123',
        message_id: null,
        data: {},
      };
      const chunk = encoder.encode(
        'data: ' + JSON.stringify(doneEvent) + '\n\n'
      );

      let readCalls = 0;
      const reader = {
        read: async () => {
          readCalls += 1;
          if (readCalls === 1) return { value: chunk, done: false };
          return { value: undefined, done: true };
        },
        cancel: vi.fn(),
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        body: { getReader: () => reader },
      });

      await streamChatMessage(null, 'Hello', callbacks);

      expect(callbacks.onDone).toHaveBeenCalled();
      expect(callbacks.onError).not.toHaveBeenCalled();
    });

    it('calls onError with parse_error when SSE message is malformed', async () => {
      const callbacks = {
        onError: vi.fn(),
      };

      const encoder = new TextEncoder();
      const chunk = encoder.encode('data: {invalid json\n\n');

      let readCalls = 0;
      const reader = {
        read: async () => {
          readCalls += 1;
          if (readCalls === 1) return { value: chunk, done: false };
          return { value: undefined, done: true };
        },
        cancel: vi.fn(),
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        body: { getReader: () => reader },
      });

      await streamChatMessage(null, 'Hello', callbacks);

      expect(callbacks.onError).toHaveBeenCalledWith(
        'parse_error',
        'Failed to process the assistant response. Please try again.'
      );
    });

    it('uses fallback error fields when error_code/detail are missing', async () => {
      const callbacks = {
        onError: vi.fn(),
      };

      const encoder = new TextEncoder();
      const errorEvent = {
        event: 'error',
        conversation_id: 'conv-123',
        message_id: null,
        data: { message: 'Something went wrong' },
      };
      const chunk = encoder.encode(
        'data: ' + JSON.stringify(errorEvent) + '\n\n'
      );

      let readCalls = 0;
      const reader = {
        read: async () => {
          readCalls += 1;
          if (readCalls === 1) return { value: chunk, done: false };
          return { value: undefined, done: true };
        },
        cancel: vi.fn(),
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        body: { getReader: () => reader },
      });

      await streamChatMessage(null, 'Hello', callbacks);

      expect(callbacks.onError).toHaveBeenCalledWith(
        'assistant_error',
        'Something went wrong'
      );
    });

    it('uses code field as fallback for error_code', async () => {
      const callbacks = {
        onError: vi.fn(),
      };

      const encoder = new TextEncoder();
      const errorEvent = {
        event: 'error',
        conversation_id: 'conv-123',
        message_id: null,
        data: { code: 'timeout', error: 'Request timed out' },
      };
      const chunk = encoder.encode(
        'data: ' + JSON.stringify(errorEvent) + '\n\n'
      );

      let readCalls = 0;
      const reader = {
        read: async () => {
          readCalls += 1;
          if (readCalls === 1) return { value: chunk, done: false };
          return { value: undefined, done: true };
        },
        cancel: vi.fn(),
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        body: { getReader: () => reader },
      });

      await streamChatMessage(null, 'Hello', callbacks);

      expect(callbacks.onError).toHaveBeenCalledWith(
        'timeout',
        'Request timed out'
      );
    });
  });

  // ---------------------------------------------------------------------------
  // fetchConversations
  // ---------------------------------------------------------------------------

  describe('fetchConversations', () => {
    it('fetches conversations with default pagination', async () => {
      const mockResponse = {
        conversations: [
          {
            id: 'conv-1',
            title: 'Test conversation',
            created_at: '2026-01-17T10:00:00Z',
            last_activity_at: '2026-01-17T11:00:00Z',
            recipe_context: {
              recipe_id: 'recipe-1',
              recipe_title: 'Tomato Soup',
              is_current: true,
            },
          },
          {
            id: 'conv-2',
            title: 'General conversation',
            created_at: '2026-01-16T10:00:00Z',
            last_activity_at: '2026-01-16T11:00:00Z',
            recipe_context: null,
          },
        ],
        total: 2,
        has_more: false,
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        json: vi.fn().mockResolvedValue(mockResponse),
      });

      const result = await fetchConversations();

      expect(global.fetch).toHaveBeenCalledWith(
        'http://api/api/v1/chat/conversations?limit=20&offset=0',
        expect.objectContaining({
          method: 'GET',
          headers: { Authorization: 'Bearer test-token' },
        })
      );
      expect(result).toEqual(mockResponse);
      expect(result.conversations[0].recipe_context).toEqual({
        recipe_id: 'recipe-1',
        recipe_title: 'Tomato Soup',
        is_current: true,
      });
      expect(result.conversations[1].recipe_context).toBeNull();
    });

    it('fetches conversations with custom pagination', async () => {
      const mockResponse = {
        conversations: [],
        total: 50,
        has_more: true,
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        json: vi.fn().mockResolvedValue(mockResponse),
      });

      await fetchConversations(10, 20);

      expect(global.fetch).toHaveBeenCalledWith(
        'http://api/api/v1/chat/conversations?limit=10&offset=20',
        expect.anything()
      );
    });

    it('throws ApiErrorImpl on HTTP error', async () => {
      global.fetch = vi.fn().mockResolvedValue({
        ok: false,
        status: 500,
        statusText: 'Server Error',
        text: vi.fn().mockResolvedValue(JSON.stringify({ detail: 'DB error' })),
      });

      await expect(fetchConversations()).rejects.toThrow(ApiErrorImpl);

      await expect(fetchConversations()).rejects.toMatchObject({
        status: 500,
        message: 'DB error',
      });
    });
  });

  // ---------------------------------------------------------------------------
  // Recipe conversation lifecycle
  // ---------------------------------------------------------------------------

  describe('recipe conversation lifecycle', () => {
    const contextualSummary = {
      id: 'conv-recipe-1',
      title: 'Tomato Soup',
      created_at: '2026-09-29T10:00:00Z',
      last_activity_at: '2026-09-29T10:00:00Z',
      recipe_context: {
        recipe_id: 'recipe-1',
        recipe_title: 'Tomato Soup',
        is_current: true,
      },
    };

    it('resumes the current recipe conversation with POST and returns its summary', async () => {
      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: vi.fn().mockResolvedValue(contextualSummary),
      });

      const result = await resumeRecipeConversation('recipe-1');

      expect(global.fetch).toHaveBeenCalledWith(
        'http://api/api/v1/chat/recipes/recipe-1/conversations/resume',
        {
          method: 'POST',
          credentials: 'include',
          headers: expect.objectContaining({
            Authorization: expect.any(String),
          }),
        }
      );
      expect(result).toEqual(contextualSummary);
    });

    it('keeps resume requests isolated to the requested recipe', async () => {
      const secondSummary = {
        ...contextualSummary,
        id: 'conv-recipe-2',
        title: 'Vegetable Curry',
        recipe_context: {
          recipe_id: 'recipe-2',
          recipe_title: 'Vegetable Curry',
          is_current: true,
        },
      };
      global.fetch = vi
        .fn()
        .mockResolvedValueOnce({
          ok: true,
          status: 200,
          json: vi.fn().mockResolvedValue(contextualSummary),
        })
        .mockResolvedValueOnce({
          ok: true,
          status: 200,
          json: vi.fn().mockResolvedValue(secondSummary),
        });

      const first = await resumeRecipeConversation('recipe-1');
      const second = await resumeRecipeConversation('recipe-2');

      expect(global.fetch).toHaveBeenNthCalledWith(
        1,
        'http://api/api/v1/chat/recipes/recipe-1/conversations/resume',
        expect.objectContaining({ method: 'POST' })
      );
      expect(global.fetch).toHaveBeenNthCalledWith(
        2,
        'http://api/api/v1/chat/recipes/recipe-2/conversations/resume',
        expect.objectContaining({ method: 'POST' })
      );
      expect(first.recipe_context?.recipe_id).toBe('recipe-1');
      expect(second.recipe_context?.recipe_id).toBe('recipe-2');
    });

    it('creates and selects a new recipe conversation with POST', async () => {
      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        status: 201,
        json: vi.fn().mockResolvedValue(contextualSummary),
      });

      const result = await createRecipeConversation('recipe-1');

      expect(global.fetch).toHaveBeenCalledWith(
        'http://api/api/v1/chat/recipes/recipe-1/conversations',
        {
          method: 'POST',
          credentials: 'include',
          headers: expect.objectContaining({
            Authorization: expect.any(String),
          }),
        }
      );
      expect(result).toEqual(contextualSummary);
    });

    it('selects an older contextual conversation with POST', async () => {
      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: vi.fn().mockResolvedValue(contextualSummary),
      });

      const result = await selectRecipeConversation('conv-recipe-1');

      expect(global.fetch).toHaveBeenCalledWith(
        'http://api/api/v1/chat/conversations/conv-recipe-1/select',
        {
          method: 'POST',
          credentials: 'include',
          headers: expect.objectContaining({
            Authorization: expect.any(String),
          }),
        }
      );
      expect(result).toEqual(contextualSummary);
    });

    it.each([403, 404, 500])(
      'retains HTTP status %i for every lifecycle operation',
      async (status) => {
        const requests = [
          () => resumeRecipeConversation('missing-recipe'),
          () => createRecipeConversation('missing-recipe'),
          () => selectRecipeConversation('missing-conversation'),
        ];

        for (const request of requests) {
          global.fetch = vi.fn().mockResolvedValueOnce({
            ok: false,
            status,
            statusText: 'Request failed',
            text: vi
              .fn()
              .mockResolvedValue(JSON.stringify({ detail: 'Request failed' })),
          });

          await expect(request()).rejects.toMatchObject({
            name: 'ApiError',
            status,
            message: 'Request failed',
          });
        }
      }
    );

    it('preserves network failures for every lifecycle operation', async () => {
      const networkError = new TypeError('Failed to fetch');
      const requests = [
        () => resumeRecipeConversation('recipe-1'),
        () => createRecipeConversation('recipe-1'),
        () => selectRecipeConversation('conversation-1'),
      ];

      for (const request of requests) {
        global.fetch = vi.fn().mockRejectedValueOnce(networkError);
        await expect(request()).rejects.toBe(networkError);
      }
    });

    it('preserves session-expiry logout behavior on lifecycle 401 responses', async () => {
      global.fetch = vi
        .fn()
        .mockResolvedValueOnce({
          ok: false,
          status: 401,
          statusText: 'Unauthorized',
          clone: () => ({
            json: async () => ({
              detail: 'Could not validate credentials',
            }),
          }),
          text: vi.fn().mockResolvedValue(
            JSON.stringify({
              detail: 'Could not validate credentials',
            })
          ),
        })
        .mockResolvedValueOnce({
          ok: false,
          status: 401,
        });

      await expect(resumeRecipeConversation('recipe-1')).rejects.toMatchObject({
        status: 401,
      });
      expect(logoutMock).toHaveBeenCalledWith('expired');
    });
  });

  // ---------------------------------------------------------------------------
  // fetchMessages
  // ---------------------------------------------------------------------------

  describe('fetchMessages', () => {
    it('fetches messages with default limit', async () => {
      const mockResponse = {
        messages: [
          {
            id: 'msg-1',
            role: 'user',
            content_blocks: [{ type: 'text', text: 'Hello' }],
            created_at: '2026-01-17T10:00:00Z',
          },
        ],
        has_more: false,
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        json: vi.fn().mockResolvedValue(mockResponse),
      });

      const result = await fetchMessages('conv-123');

      expect(global.fetch).toHaveBeenCalledWith(
        'http://api/api/v1/chat/conversations/conv-123/messages?limit=50',
        expect.objectContaining({
          method: 'GET',
          headers: { Authorization: 'Bearer test-token' },
        })
      );
      expect(result).toEqual(mockResponse);
    });

    it('fetches messages with beforeId cursor', async () => {
      const mockResponse = {
        messages: [],
        has_more: false,
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        json: vi.fn().mockResolvedValue(mockResponse),
      });

      await fetchMessages('conv-123', 25, 'msg-50');

      expect(global.fetch).toHaveBeenCalledWith(
        'http://api/api/v1/chat/conversations/conv-123/messages?limit=25&before_id=msg-50',
        expect.anything()
      );
    });

    it('throws ApiErrorImpl on HTTP error', async () => {
      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: false,
        status: 404,
        statusText: 'Not Found',
        text: vi
          .fn()
          .mockResolvedValue(
            JSON.stringify({ detail: 'Conversation not found' })
          ),
      });

      await expect(fetchMessages('conv-not-exist')).rejects.toThrow(
        ApiErrorImpl
      );
    });
  });

  // ---------------------------------------------------------------------------
  // acceptAction
  // ---------------------------------------------------------------------------

  describe('acceptAction', () => {
    it('sends POST to accept endpoint with confirmation', async () => {
      const mockResponse = {
        success: true,
        action_id: 'action-123',
        status: 'accepted',
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        json: vi.fn().mockResolvedValue(mockResponse),
      });

      const result = await acceptAction('prop-123');

      expect(global.fetch).toHaveBeenCalledWith(
        'http://api/api/v1/chat/actions/prop-123/accept',
        expect.objectContaining({
          method: 'POST',
          headers: expect.objectContaining({
            'Content-Type': 'application/json',
            Authorization: 'Bearer test-token',
          }),
          body: JSON.stringify({ confirmed: true }),
        })
      );
      expect(result).toEqual(mockResponse);
    });

    it('sends confirmation: false when specified', async () => {
      const mockResponse = {
        success: true,
        action_id: 'action-123',
        status: 'pending',
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        json: vi.fn().mockResolvedValue(mockResponse),
      });

      await acceptAction('prop-123', false);

      expect(global.fetch).toHaveBeenCalledWith(
        expect.anything(),
        expect.objectContaining({
          body: JSON.stringify({ confirmed: false }),
        })
      );
    });

    it('throws ApiErrorImpl on HTTP error', async () => {
      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: false,
        status: 400,
        statusText: 'Bad Request',
        text: vi
          .fn()
          .mockResolvedValue(JSON.stringify({ detail: 'Action expired' })),
      });

      await expect(acceptAction('prop-expired')).rejects.toThrow(ApiErrorImpl);
    });
  });

  // ---------------------------------------------------------------------------
  // cancelAction
  // ---------------------------------------------------------------------------

  describe('cancelAction', () => {
    it('sends POST to cancel endpoint', async () => {
      const mockResponse = {
        success: true,
        action_id: 'action-123',
        status: 'canceled',
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        json: vi.fn().mockResolvedValue(mockResponse),
      });

      const result = await cancelAction('prop-123');

      expect(global.fetch).toHaveBeenCalledWith(
        'http://api/api/v1/chat/actions/prop-123/cancel',
        expect.objectContaining({
          method: 'POST',
          headers: { Authorization: 'Bearer test-token' },
        })
      );
      expect(result).toEqual(mockResponse);
    });

    it('throws ApiErrorImpl on HTTP error', async () => {
      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: false,
        status: 404,
        statusText: 'Not Found',
        text: vi
          .fn()
          .mockResolvedValue(JSON.stringify({ detail: 'Action not found' })),
      });

      await expect(cancelAction('prop-not-exist')).rejects.toThrow(
        ApiErrorImpl
      );
    });
  });

  // ---------------------------------------------------------------------------
  // deleteConversation
  // ---------------------------------------------------------------------------

  describe('deleteConversation', () => {
    it('sends DELETE to correct endpoint', async () => {
      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        status: 204,
      });

      await deleteConversation('conv-123');

      expect(global.fetch).toHaveBeenCalledWith(
        'http://api/api/v1/chat/conversations/conv-123',
        expect.objectContaining({
          method: 'DELETE',
          headers: { Authorization: 'Bearer test-token' },
        })
      );
    });

    it('throws ApiErrorImpl when conversation not found', async () => {
      const mockErrorResponse = {
        ok: false,
        status: 404,
        statusText: 'Not Found',
        text: vi
          .fn()
          .mockResolvedValue(
            JSON.stringify({ detail: 'Conversation not found' })
          ),
      };

      global.fetch = vi.fn().mockResolvedValue(mockErrorResponse);

      await expect(deleteConversation('conv-not-exist')).rejects.toThrow(
        ApiErrorImpl
      );

      // Reset the mock for second call
      global.fetch = vi.fn().mockResolvedValue(mockErrorResponse);

      await expect(deleteConversation('conv-not-exist')).rejects.toMatchObject({
        status: 404,
        message: 'Conversation not found',
      });
    });

    it('throws ApiErrorImpl on HTTP error', async () => {
      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: false,
        status: 500,
        statusText: 'Internal Server Error',
        text: vi
          .fn()
          .mockResolvedValue(JSON.stringify({ detail: 'Database error' })),
      });

      await expect(deleteConversation('conv-123')).rejects.toThrow(
        ApiErrorImpl
      );
    });
  });

  // ---------------------------------------------------------------------------
  // Auth header handling
  // ---------------------------------------------------------------------------

  describe('auth header handling', () => {
    it('does not include auth header when no token', async () => {
      tokenValue = null;

      const mockResponse = {
        conversations: [],
        total: 0,
        has_more: false,
      };

      global.fetch = vi.fn().mockResolvedValueOnce({
        ok: true,
        json: vi.fn().mockResolvedValue(mockResponse),
      });

      await fetchConversations();

      expect(global.fetch).toHaveBeenCalledWith(
        expect.anything(),
        expect.objectContaining({
          headers: {},
        })
      );
    });
  });
});
