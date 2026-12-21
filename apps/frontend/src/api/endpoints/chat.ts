/**
 * Chat API endpoints for streaming chat and conversation history.
 *
 * Implements SSE streaming using fetch + ReadableStream pattern for
 * proper Authorization header support.
 */

import { logger } from '../../lib/logger';
import {
  buildTelemetryRequestHeaders,
  type ProductTelemetryRequestMetadata,
} from '../../lib/telemetry';
import { useAuthStore } from '../../stores/useAuthStore';
import { ApiErrorImpl } from '../../types/api';
import type {
  ChatContentBlock,
  ChatSseEvent,
  ChatStreamCallbacks,
  ConversationListResponse,
  ConversationSummary,
  MessageHistoryResponse,
} from '../../types/Chat';
import { getApiBaseUrl } from '../client';
import { authenticatedFetch } from '../session';

/**
 * Gets auth headers for API requests.
 */
function getAuthHeaders(): Record<string, string> {
  const token = useAuthStore.getState().token;
  return token ? { Authorization: `Bearer ${token}` } : {};
}

async function parseConversationSummaryResponse(
  response: Response
): Promise<ConversationSummary> {
  if (!response.ok) {
    const errorText = await response.text();
    let errorDetail = `HTTP ${response.status}: ${response.statusText}`;

    try {
      const errorJson = JSON.parse(errorText);
      errorDetail = errorJson.detail || errorDetail;
    } catch {
      // Use default error detail
    }

    throw new ApiErrorImpl(errorDetail, response.status, 'http_error');
  }

  return response.json();
}

// -----------------------------------------------------------------------------
// Streaming Chat API
// -----------------------------------------------------------------------------

/**
 * Stream a chat message to the backend and receive SSE events.
 *
 * Uses fetch + ReadableStream pattern for proper auth header support.
 * Follows the pattern from aiDrafts.ts extractRecipeStreamFetch.
 *
 * @param conversationId - Optional conversation ID (null for new conversation)
 * @param content - The user message content
 * @param callbacks - Callbacks for handling SSE events
 * @returns AbortController for cancellation
 */
export async function streamChatMessage(
  conversationId: string | null,
  content: string,
  callbacks: ChatStreamCallbacks,
  title?: string,
  telemetryMetadata?: ProductTelemetryRequestMetadata,
  signal?: AbortSignal,
  allowConversationCreation = false
): Promise<void> {
  const internalController = signal ? null : new AbortController();
  const effectiveSignal = signal ?? internalController!.signal;
  const API_BASE_URL = getApiBaseUrl();

  // Build endpoint URL
  const endpoint = conversationId
    ? `/api/v1/chat/conversations/${conversationId}/messages/stream`
    : '/api/v1/chat/stream';

  const url = `${API_BASE_URL}${endpoint}`;

  // Get client timezone context
  const userTimezone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const currentDatetime = new Date().toISOString();

  const telemetryHeaders = buildTelemetryRequestHeaders(telemetryMetadata);

  try {
    let creationAuthorization: string | undefined;
    if (allowConversationCreation && conversationId) {
      const authorizationResponse = await authenticatedFetch(
        `${API_BASE_URL}/api/v1/chat/conversations/${conversationId}/creation-authorization`,
        {
          method: 'POST',
          headers: getAuthHeaders(),
          signal: effectiveSignal,
        }
      );
      if (!authorizationResponse.ok) {
        callbacks.onError?.(
          'http_error',
          `Unable to start conversation (HTTP ${authorizationResponse.status}).`
        );
        return;
      }
      const authorization: unknown = await authorizationResponse.json();
      if (
        !authorization ||
        typeof authorization !== 'object' ||
        !('creation_authorization' in authorization) ||
        typeof authorization.creation_authorization !== 'string'
      ) {
        throw new Error('Invalid conversation creation authorization');
      }
      creationAuthorization = authorization.creation_authorization;
      if (effectiveSignal.aborted) return;
    }

    const response = await authenticatedFetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...telemetryHeaders,
        ...getAuthHeaders(),
      },
      body: JSON.stringify({
        content,
        ...(title ? { title } : {}),
        ...(creationAuthorization
          ? { creation_authorization: creationAuthorization }
          : {}),
        client_context: {
          user_timezone: userTimezone,
          current_datetime: currentDatetime,
        },
      }),
      signal: effectiveSignal,
    });

    if (!response.ok) {
      const errorText = await response.text();
      let errorDetail = `HTTP ${response.status}: ${response.statusText}`;

      try {
        const errorJson = JSON.parse(errorText);
        errorDetail = errorJson.detail || errorDetail;
      } catch {
        // Use default error detail
      }

      callbacks.onError?.('http_error', errorDetail);
      return;
    }

    if (!response.body) {
      callbacks.onError?.('no_body', 'No response body');
      return;
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let sawTerminalEvent = false;

    // Process the SSE stream
    while (true) {
      const { value, done } = await reader.read();

      if (done) {
        if (!sawTerminalEvent) {
          callbacks.onError?.(
            'stream_closed',
            'The assistant connection closed unexpectedly. Please try again.'
          );
        }
        break;
      }

      buffer += decoder.decode(value, { stream: true });
      let shouldStopReading = false;

      // Process complete SSE messages (delimiter is \n\n)
      let newlineIndex;
      while ((newlineIndex = buffer.indexOf('\n\n')) !== -1) {
        const chunk = buffer.slice(0, newlineIndex).trim();
        buffer = buffer.slice(newlineIndex + 2);

        if (!chunk || !chunk.startsWith('data: ')) {
          continue;
        }

        // Extract JSON from SSE data: line
        const jsonStr = chunk.slice(6); // Remove "data: " prefix

        try {
          const event = JSON.parse(jsonStr) as ChatSseEvent;
          handleSseEvent(event, callbacks);

          // Terminal events
          if (event.event === 'done' || event.event === 'error') {
            sawTerminalEvent = true;
            void reader.cancel();
            shouldStopReading = true;
            break;
          }
        } catch (err) {
          logger.error('Failed to parse SSE message:', err);
          callbacks.onError?.(
            'parse_error',
            'Failed to process the assistant response. Please try again.'
          );
          sawTerminalEvent = true;
          void reader.cancel();
          shouldStopReading = true;
          break;
        }
      }

      if (shouldStopReading) {
        break;
      }
    }
  } catch (err) {
    if ((err as Error).name === 'AbortError') {
      // Request was cancelled, don't call onError
      return;
    }

    callbacks.onError?.(
      'stream_error',
      (err as Error).message || 'Stream request failed'
    );
  }
}

/**
 * Handle individual SSE events and dispatch to appropriate callbacks.
 */
function handleSseEvent(
  event: ChatSseEvent,
  callbacks: ChatStreamCallbacks
): void {
  const messageId = event.message_id || '';

  switch (event.event) {
    case 'status': {
      const status = (event.data.status as string) || '';
      const detail = event.data.detail as string | undefined;
      if (messageId) callbacks.onStatus?.(status, detail, messageId);
      else callbacks.onStatus?.(status, detail);
      break;
    }

    case 'message.delta': {
      const delta = (event.data.delta as string) || '';
      callbacks.onDelta?.(delta, messageId);
      break;
    }

    case 'blocks.append': {
      const blocks = (event.data.blocks as ChatContentBlock[]) || [];
      callbacks.onBlocksAppend?.(blocks, messageId);
      break;
    }

    case 'message.complete': {
      callbacks.onComplete?.(messageId);
      break;
    }

    case 'error': {
      const errorCode =
        (event.data.error_code as string) ||
        (event.data.code as string) ||
        'assistant_error';
      const detail =
        (event.data.detail as string) ||
        (event.data.message as string) ||
        (event.data.error as string) ||
        'Unknown error';
      if (messageId) callbacks.onError?.(errorCode, detail, messageId);
      else callbacks.onError?.(errorCode, detail);
      break;
    }

    case 'done': {
      callbacks.onDone?.();
      break;
    }

    case 'tool.started': {
      const toolName = (event.data.tool_name as string) || '';
      callbacks.onToolStarted?.(toolName, event.data);
      break;
    }

    case 'tool.proposed': {
      const proposalId = (event.data.proposal_id as string) || '';
      callbacks.onToolProposed?.(proposalId, event.data);
      break;
    }

    case 'tool.result': {
      callbacks.onToolResult?.(event.data);
      break;
    }

    case 'tool.canceled':
    case 'memory.updated':
    case 'summary.updated':
      // These events are logged but not yet handled by UI
      logger.debug(`Chat SSE event: ${event.event}`, event.data);
      break;

    default:
      logger.warn(`Unknown chat SSE event type: ${event.event}`);
  }
}

// -----------------------------------------------------------------------------
// Conversation History API
// -----------------------------------------------------------------------------

/**
 * Fetch the list of conversations for the current user.
 *
 * @param limit - Maximum number of conversations to return (default 20)
 * @param offset - Offset for pagination (default 0)
 * @returns Paginated conversation list
 */
export async function fetchConversations(
  limit = 20,
  offset = 0
): Promise<ConversationListResponse> {
  const API_BASE_URL = getApiBaseUrl();
  const params = new URLSearchParams({
    limit: limit.toString(),
    offset: offset.toString(),
  });

  const url = `${API_BASE_URL}/api/v1/chat/conversations?${params.toString()}`;

  const response = await authenticatedFetch(url, {
    method: 'GET',
    headers: getAuthHeaders(),
  });

  if (!response.ok) {
    const errorText = await response.text();
    let errorDetail = `HTTP ${response.status}: ${response.statusText}`;

    try {
      const errorJson = JSON.parse(errorText);
      errorDetail = errorJson.detail || errorDetail;
    } catch {
      // Use default error detail
    }

    throw new ApiErrorImpl(errorDetail, response.status, 'http_error');
  }

  return response.json();
}

/**
 * Resume the current conversation for a recipe, creating one when absent.
 *
 * @param recipeId - The recipe ID
 * @returns The current persisted contextual conversation
 */
export async function resumeRecipeConversation(
  recipeId: string
): Promise<ConversationSummary> {
  const API_BASE_URL = getApiBaseUrl();
  const url = `${API_BASE_URL}/api/v1/chat/recipes/${recipeId}/conversations/resume`;

  const response = await authenticatedFetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
  });

  return parseConversationSummaryResponse(response);
}

/**
 * Create and select a new conversation for a recipe.
 *
 * @param recipeId - The recipe ID
 * @returns The newly persisted contextual conversation
 */
export async function createRecipeConversation(
  recipeId: string
): Promise<ConversationSummary> {
  const API_BASE_URL = getApiBaseUrl();
  const url = `${API_BASE_URL}/api/v1/chat/recipes/${recipeId}/conversations`;

  const response = await authenticatedFetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
  });

  return parseConversationSummaryResponse(response);
}

/**
 * Select an existing contextual conversation as current for its recipe.
 *
 * @param conversationId - The contextual conversation ID
 * @returns The selected contextual conversation
 */
export async function selectRecipeConversation(
  conversationId: string
): Promise<ConversationSummary> {
  const API_BASE_URL = getApiBaseUrl();
  const url = `${API_BASE_URL}/api/v1/chat/conversations/${conversationId}/select`;

  const response = await authenticatedFetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
  });

  return parseConversationSummaryResponse(response);
}

/**
 * Fetch message history for a specific conversation.
 *
 * @param conversationId - The conversation ID
 * @param limit - Maximum number of messages to return (default 50)
 * @param beforeId - Optional cursor for pagination (fetch messages before this ID)
 * @returns Paginated message history
 */
export async function fetchMessages(
  conversationId: string,
  limit = 50,
  beforeId?: string
): Promise<MessageHistoryResponse> {
  const API_BASE_URL = getApiBaseUrl();
  const params = new URLSearchParams({
    limit: limit.toString(),
  });

  if (beforeId) {
    params.append('before_id', beforeId);
  }

  const url = `${API_BASE_URL}/api/v1/chat/conversations/${conversationId}/messages?${params.toString()}`;

  const response = await authenticatedFetch(url, {
    method: 'GET',
    headers: getAuthHeaders(),
  });

  if (!response.ok) {
    const errorText = await response.text();
    let errorDetail = `HTTP ${response.status}: ${response.statusText}`;

    try {
      const errorJson = JSON.parse(errorText);
      errorDetail = errorJson.detail || errorDetail;
    } catch {
      // Use default error detail
    }

    throw new ApiErrorImpl(errorDetail, response.status, 'http_error');
  }

  return response.json();
}

/**
 * Delete a conversation and all its messages.
 *
 * @param conversationId - The conversation ID to delete
 * @returns Promise that resolves when deletion is complete
 */
export async function deleteConversation(
  conversationId: string
): Promise<void> {
  const API_BASE_URL = getApiBaseUrl();
  const url = `${API_BASE_URL}/api/v1/chat/conversations/${conversationId}`;

  const response = await authenticatedFetch(url, {
    method: 'DELETE',
    headers: getAuthHeaders(),
  });

  if (!response.ok) {
    const errorText = await response.text();
    let errorDetail = `HTTP ${response.status}: ${response.statusText}`;

    try {
      const errorJson = JSON.parse(errorText);
      errorDetail = errorJson.detail || errorDetail;
    } catch {
      // Use default error detail
    }

    throw new ApiErrorImpl(errorDetail, response.status, 'http_error');
  }

  // DELETE returns 204 No Content on success
}

// -----------------------------------------------------------------------------
// Action API
// -----------------------------------------------------------------------------

/**
 * Accept a proposed action.
 *
 * @param proposalId - The action proposal ID
 * @param confirmed - Whether the action is confirmed (default true)
 * @returns Action response with result
 */
export async function acceptAction(
  proposalId: string,
  confirmed = true
): Promise<{ success: boolean; action_id: string; status: string }> {
  const API_BASE_URL = getApiBaseUrl();
  const url = `${API_BASE_URL}/api/v1/chat/actions/${proposalId}/accept`;

  const response = await authenticatedFetch(url, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...getAuthHeaders(),
    },
    body: JSON.stringify({ confirmed }),
  });

  if (!response.ok) {
    const errorText = await response.text();
    let errorDetail = `HTTP ${response.status}: ${response.statusText}`;

    try {
      const errorJson = JSON.parse(errorText);
      errorDetail = errorJson.detail || errorDetail;
    } catch {
      // Use default error detail
    }

    throw new ApiErrorImpl(errorDetail, response.status, 'http_error');
  }

  return response.json();
}

/**
 * Cancel a proposed action.
 *
 * @param proposalId - The action proposal ID
 * @returns Action response
 */
export async function cancelAction(
  proposalId: string
): Promise<{ success: boolean; action_id: string; status: string }> {
  const API_BASE_URL = getApiBaseUrl();
  const url = `${API_BASE_URL}/api/v1/chat/actions/${proposalId}/cancel`;

  const response = await authenticatedFetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
  });

  if (!response.ok) {
    const errorText = await response.text();
    let errorDetail = `HTTP ${response.status}: ${response.statusText}`;

    try {
      const errorJson = JSON.parse(errorText);
      errorDetail = errorJson.detail || errorDetail;
    } catch {
      // Use default error detail
    }

    throw new ApiErrorImpl(errorDetail, response.status, 'http_error');
  }

  return response.json();
}
