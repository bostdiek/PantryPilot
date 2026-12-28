import { create } from 'zustand';
import { persist } from 'zustand/middleware';

import {
  acceptAction,
  createRecipeConversation as apiCreateRecipeConversation,
  deleteConversation as apiDeleteConversation,
  cancelAction,
  fetchConversations,
  fetchMessages,
  resumeRecipeConversation as apiResumeRecipeConversation,
  selectRecipeConversation as apiSelectRecipeConversation,
  streamChatMessage,
} from '../api/endpoints/chat';
import { logger } from '../lib/logger';
import {
  classifyTelemetryError,
  createProductTelemetryRequestMetadata,
  emitProductTelemetryEvent,
  getTelemetryLatencyMs,
} from '../lib/telemetry';
import { ApiErrorImpl } from '../types/api';
import type { ChatContentBlock, ConversationSummary } from '../types/Chat';
import { savePendingChatRecovery } from '../utils/sessionRecovery';
import { useAuthStore } from './useAuthStore';

export type ChatRole = 'user' | 'assistant';

export interface Conversation {
  id: string;
  title: string | null;
  createdAt: string; // ISO
  lastMessageAt: string; // ISO
  isLocalOnly?: boolean;
  recipeContext?: {
    recipeId: string;
    recipeTitle: string;
    isCurrent: boolean;
  };
}

export interface Message {
  id: string;
  conversationId: string;
  role: ChatRole;
  /** Plain text content (for user messages) */
  content?: string;
  /** Structured content blocks (for assistant messages) */
  blocks?: ChatContentBlock[];
  createdAt: string; // ISO
  /** Whether the message is currently being streamed */
  isStreaming?: boolean;
  /** Current status text to show during streaming (e.g., "Searching recipes...") */
  statusText?: string;
  streamError?: string;
  isLocalOnly?: boolean;
}

export interface TerminalHistoryState {
  user: Message;
  assistant: Message;
  previousMessageId?: string;
  serverUserId?: string;
  serverAssistantId?: string;
  nextServerAssistantId?: string;
  ambiguous?: boolean;
}

export interface ChatState {
  hasHydrated: boolean;
  conversations: Conversation[];
  activeConversationId: string | null;
  /** Last selected general conversation, kept separate from recipe context. */
  activeGeneralConversationId: string | null;
  /** Last server-reconciled selection for each recipe. */
  activeRecipeConversationIds: Record<string, string>;
  /** Recipe selections confirmed by the server during this browser session. */
  confirmedRecipeConversationIds: Record<string, string>;
  messagesByConversationId: Record<string, Message[]>;
  isLoading: boolean;
  /** Whether an assistant response is currently streaming */
  isStreaming: boolean;
  /** ID of the message currently being streamed */
  streamingMessageId: string | null;
  streamingConversationId: string | null;
  /** Locally generated replies not yet reconciled with server history. */
  pendingHistoryByConversationId: Record<string, string | null>;
  terminalHistoryByConversationId: Record<string, TerminalHistoryState[]>;
  /** Account that owns the locally cached conversations and terminal replies. */
  accountId: string | null;
  /** Current error message, if any */
  error: string | null;
  /** AbortController for canceling the current stream */
  _abortController: AbortController | null;

  /** Whether there are older messages to load for each conversation */
  hasPreviousMessagesByConversationId: Record<string, boolean>;
  /** Oldest message returned by the server, excluding local overlays. */
  oldestServerMessageIdByConversationId: Record<string, string>;

  loadConversations: () => Promise<void>;
  loadMessages: (conversationId: string) => Promise<void>;
  loadMoreMessages: (conversationId: string) => Promise<void>;
  createConversation: (title?: string) => Promise<void>;
  resumeRecipeConversation: (recipeId: string) => Promise<void>;
  createRecipeConversation: (recipeId: string) => Promise<void>;
  /** Resolves true only when this request selected the conversation. */
  switchConversation: (id: string) => Promise<boolean>;
  deleteConversation: (id: string) => Promise<void>;
  sendMessage: (text: string) => Promise<void>;
  cancelPendingAssistantReply: () => void;
  clearConversation: (id: string) => void;
  acceptAction: (actionId: string) => Promise<void>;
  cancelAction: (actionId: string) => Promise<void>;
  appendLocalAssistantMessage: (text: string, conversationId?: string) => void;
  clearError: () => void;
}

const MAX_MESSAGES_PER_CONVERSATION = 200;
const MAX_TERMINAL_TURNS_PER_CONVERSATION = 100;
const CHAT_STORE_VERSION = 1;
let recipeResumeRequestSequence = 0;
let chatSessionGeneration = 0;
const recipeSelectionQueues = new Map<string, Promise<unknown>>();
let pendingRecipeCreate: {
  recipeId: string;
  requestSequence: number;
  promise: Promise<void>;
} | null = null;

/**
 * Resume, create, and select each change the server's current thread for a
 * recipe, so they run one at a time per recipe in issue order. Combined with
 * the latest-request guard, the last-issued selection is both applied locally
 * and current on the server.
 */
function enqueueRecipeSelection<T>(
  recipeId: string,
  operation: () => Promise<T>
): Promise<T> {
  const generation = chatSessionGeneration;
  const run = () => {
    if (generation !== chatSessionGeneration) {
      return Promise.reject(new Error('Chat session changed'));
    }
    return operation();
  };
  const previous = recipeSelectionQueues.get(recipeId);
  const result = previous ? previous.then(run, run) : run();
  const settled = result.catch(() => undefined);
  recipeSelectionQueues.set(recipeId, settled);
  void settled.then(() => {
    if (recipeSelectionQueues.get(recipeId) === settled) {
      recipeSelectionQueues.delete(recipeId);
    }
  });
  return result;
}

type PersistedChatState = Partial<ChatState>;

/**
 * Chats persisted before `isLocalOnly` existed have no marker. A general chat
 * without messages was never sent to the server, so keep it as a local draft
 * instead of dropping it on the first list refresh.
 */
function migratePersistedChatState(
  persistedState: unknown,
  version: number
): PersistedChatState {
  const state = (persistedState ?? {}) as PersistedChatState;
  if (version >= 1 || !Array.isArray(state.conversations)) return state;

  const messagesByConversationId = state.messagesByConversationId ?? {};
  return {
    ...state,
    conversations: state.conversations.map((conversation) =>
      !conversation.recipeContext &&
      conversation.isLocalOnly === undefined &&
      (messagesByConversationId[conversation.id]?.length ?? 0) === 0
        ? { ...conversation, isLocalOnly: true }
        : conversation
    ),
  };
}

function getNowIso(): string {
  return new Date().toISOString();
}

function createId(): string {
  const maybeId = globalThis.crypto?.randomUUID?.();
  if (maybeId) return maybeId;

  return `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function capMessages(messages: Message[]): Message[] {
  if (messages.length <= MAX_MESSAGES_PER_CONVERSATION) return messages;
  return messages.slice(-MAX_MESSAGES_PER_CONVERSATION);
}

function previousHistoryAnchor(
  messages: Message[],
  userIndex: number,
  terminalHistory: TerminalHistoryState[]
): string | undefined {
  const previous = messages.slice(0, userIndex).reverse();
  for (const message of previous) {
    const terminal = terminalHistory.find(
      (entry) => entry.assistant.id === message.id
    );
    if (terminal) return terminal.serverAssistantId ?? message.id;
    if (!message.isLocalOnly) return message.id;
  }
  return undefined;
}

function reconcileStreamHistory(
  local: Message[],
  server: Message[],
  pendingId: string | null,
  terminalHistory: TerminalHistoryState[] = [],
  pending = false,
  hasEarlierMessages = false
): { messages: Message[]; terminalHistory: TerminalHistoryState[] } | null {
  const finish = (messages: Message[]) => {
    let merged = messages;
    const resolvedIds = new Map<string, string>();
    const updated = terminalHistory.map((entry) => {
      const terminal = entry.previousMessageId
        ? {
            ...entry,
            previousMessageId:
              resolvedIds.get(entry.previousMessageId) ??
              entry.previousMessageId,
          }
        : entry;
      const firstServerMessage = server[0];
      if (
        hasEarlierMessages &&
        firstServerMessage &&
        (Boolean(terminal.serverUserId || terminal.serverAssistantId) ||
          Date.parse(terminal.user.createdAt) <
            Date.parse(firstServerMessage.createdAt)) &&
        !server.some(
          (message) =>
            message.id === terminal.serverUserId ||
            message.id === terminal.serverAssistantId ||
            message.id === terminal.user.id ||
            message.id === terminal.assistant.id
        )
      ) {
        return terminal;
      }
      const result = mergeTerminalHistory(merged, terminal);
      merged = result.messages;
      if (result.terminal.serverUserId)
        resolvedIds.set(entry.user.id, result.terminal.serverUserId);
      if (result.terminal.serverAssistantId)
        resolvedIds.set(entry.assistant.id, result.terminal.serverAssistantId);
      return result.terminal;
    });
    return { messages: merged, terminalHistory: updated };
  };
  if (pendingId) {
    const serverAssistant = server.find((message) => message.id === pendingId);
    if (!serverAssistant) return null;
    if (serverAssistant && !serverAssistant.blocks?.length) {
      const localAssistant = local.find(
        (message) =>
          message.role === 'assistant' &&
          (message.id === pendingId || message.isStreaming)
      );
      if (localAssistant?.blocks?.length) {
        return finish(
          server.map((message) =>
            message.id === pendingId
              ? { ...message, blocks: localAssistant.blocks }
              : message
          )
        );
      }
    }
    return finish(server);
  }
  if (!pending || terminalHistory.length > 0) return finish(server);
  const userIndexLocal = local
    .map((message) => message.role)
    .lastIndexOf('user');
  const localUser = local[userIndexLocal];
  if (!localUser) {
    return finish(server);
  }
  let userIndex = -1;
  for (let index = server.length - 1; index >= 0; index -= 1) {
    const message = server[index];
    if (
      message.id === localUser.id ||
      (message.role === 'user' && message.content === localUser.content)
    ) {
      userIndex = index;
      break;
    }
  }
  if (userIndex === -1) {
    const localReply = local
      .slice(userIndexLocal + 1)
      .find((message) => message.role === 'assistant');
    const reconciled = localReply
      ? [...server, localUser, localReply]
      : [...server, localUser];
    return finish(reconciled);
  }
  const localReply = local
    .slice(userIndexLocal + 1)
    .find((message) => message.role === 'assistant');
  const serverReply = server
    .slice(userIndex + 1)
    .find((message) => message.role === 'assistant');
  if (!localReply?.streamError && !localReply?.blocks?.length) {
    return finish(server);
  }
  let reconciled: Message[];
  if (serverReply) {
    reconciled = server.map((message) =>
      message.id === serverReply.id
        ? {
            ...message,
            blocks: message.blocks?.length ? message.blocks : localReply.blocks,
            streamError: localReply.streamError,
          }
        : message
    );
  } else {
    reconciled = [
      ...server.slice(0, userIndex + 1),
      localReply,
      ...server.slice(userIndex + 1),
    ];
  }
  return finish(reconciled);
}

function mergeTerminalHistory(
  server: Message[],
  terminal: TerminalHistoryState
): { messages: Message[]; terminal: TerminalHistoryState } {
  const exactAssistantIndex = server.findIndex(
    (message) =>
      message.role === 'assistant' &&
      message.id === (terminal.serverAssistantId ?? terminal.assistant.id)
  );
  if (exactAssistantIndex !== -1) {
    return {
      terminal: {
        ...terminal,
        serverAssistantId: server[exactAssistantIndex].id,
        serverUserId:
          server[exactAssistantIndex - 1]?.role === 'user'
            ? server[exactAssistantIndex - 1].id
            : terminal.serverUserId,
      },
      messages: server.map((message, index) =>
        index === exactAssistantIndex
          ? {
              ...message,
              blocks: message.blocks?.length
                ? message.blocks
                : terminal.assistant.blocks,
              streamError: terminal.assistant.streamError,
            }
          : message
      ),
    };
  }

  const anchorIndex = terminal.previousMessageId
    ? server.findIndex((message) => message.id === terminal.previousMessageId)
    : -1;
  const nextAssistantIndex = terminal.nextServerAssistantId
    ? server.findIndex(
        (message) => message.id === terminal.nextServerAssistantId
      )
    : -1;
  let nextUserIndex = server.length;
  if (nextAssistantIndex !== -1) {
    for (let index = nextAssistantIndex - 1; index >= 0; index -= 1) {
      if (server[index].role === 'user') {
        nextUserIndex = index;
        break;
      }
    }
  }
  const userIndex = server.findIndex(
    (message) =>
      message.role === 'user' &&
      (terminal.serverUserId
        ? message.id === terminal.serverUserId
        : message.id === terminal.user.id)
  );
  const matchedUserIndex =
    userIndex !== -1 || terminal.serverUserId
      ? userIndex
      : server.findIndex(
          (message, index) =>
            !terminal.ambiguous &&
            index > anchorIndex &&
            index < nextUserIndex &&
            (!terminal.nextServerAssistantId || nextAssistantIndex !== -1) &&
            (!terminal.previousMessageId || anchorIndex !== -1) &&
            message.role === 'user' &&
            message.content === terminal.user.content
        );
  if (matchedUserIndex === -1) {
    const insertAt = server.findIndex(
      (message) =>
        Date.parse(message.createdAt) > Date.parse(terminal.user.createdAt)
    );
    const position =
      anchorIndex !== -1
        ? anchorIndex + 1
        : nextAssistantIndex !== -1
          ? nextUserIndex
          : insertAt === -1
            ? server.length
            : insertAt;
    return {
      terminal,
      messages: [
        ...server.slice(0, position),
        { ...terminal.user, isLocalOnly: true },
        { ...terminal.assistant, isLocalOnly: true },
        ...server.slice(position),
      ],
    };
  }
  const next = server[matchedUserIndex + 1];
  if (!next || next.role !== 'assistant') {
    return {
      terminal: { ...terminal, serverUserId: server[matchedUserIndex].id },
      messages: [
        ...server.slice(0, matchedUserIndex + 1),
        { ...terminal.assistant, isLocalOnly: true },
        ...server.slice(matchedUserIndex + 1),
      ],
    };
  }
  const resolvedTerminal = {
    ...terminal,
    serverUserId: server[matchedUserIndex].id,
    serverAssistantId: next.id,
  };
  return {
    terminal: resolvedTerminal,
    messages: server.map((message, index) =>
      index === matchedUserIndex + 1
        ? {
            ...message,
            blocks: message.blocks?.length
              ? message.blocks
              : terminal.assistant.blocks,
            streamError: terminal.assistant.streamError,
          }
        : message
    ),
  };
}

function toConversation(summary: ConversationSummary): Conversation {
  return {
    id: summary.id,
    title: summary.title,
    createdAt: summary.created_at,
    lastMessageAt: summary.last_activity_at,
    ...(summary.recipe_context
      ? {
          recipeContext: {
            recipeId: summary.recipe_context.recipe_id,
            recipeTitle: summary.recipe_context.recipe_title,
            isCurrent: summary.recipe_context.is_current,
          },
        }
      : {}),
  };
}

function mergeConversationSummary(
  conversations: Conversation[],
  summary: ConversationSummary
): Conversation[] {
  const incoming = toConversation(summary);
  const recipeId = incoming.recipeContext?.recipeId;
  const withoutIncoming = conversations
    .filter((conversation) => conversation.id !== incoming.id)
    .map((conversation) => {
      if (
        recipeId &&
        incoming.recipeContext?.isCurrent &&
        conversation.recipeContext?.recipeId === recipeId
      ) {
        return {
          ...conversation,
          recipeContext: {
            ...conversation.recipeContext,
            isCurrent: false,
          },
        };
      }
      return conversation;
    });

  return [incoming, ...withoutIncoming];
}

function normalizeConversationSummaries(
  summaries: ConversationSummary[]
): Conversation[] {
  return summaries.reduce<Conversation[]>(
    (merged, summary) =>
      mergeConversationSummary(merged, summary).sort(
        (left, right) =>
          Date.parse(right.lastMessageAt) - Date.parse(left.lastMessageAt)
      ),
    []
  );
}

function reconcileLoadedConversationState(
  state: ChatState,
  serverConversations: Conversation[]
): Pick<
  ChatState,
  | 'conversations'
  | 'activeConversationId'
  | 'activeGeneralConversationId'
  | 'activeRecipeConversationIds'
  | 'confirmedRecipeConversationIds'
  | 'messagesByConversationId'
  | 'hasPreviousMessagesByConversationId'
  | 'oldestServerMessageIdByConversationId'
  | 'pendingHistoryByConversationId'
  | 'terminalHistoryByConversationId'
> {
  const serverRecipeConversationIds = Object.fromEntries(
    serverConversations
      .filter(
        (
          conversation
        ): conversation is Conversation & {
          recipeContext: NonNullable<Conversation['recipeContext']>;
        } => conversation.recipeContext?.isCurrent === true
      )
      .map((conversation) => [
        conversation.recipeContext.recipeId,
        conversation.id,
      ])
  );
  const serverConversationIds = new Set(
    serverConversations.map((conversation) => conversation.id)
  );
  const staleRecipeConversationIds = new Set(
    state.conversations
      .filter(
        (conversation) =>
          conversation.recipeContext &&
          !serverConversationIds.has(conversation.id)
      )
      .map((conversation) => conversation.id)
  );
  Object.values(state.activeRecipeConversationIds).forEach((conversationId) => {
    if (!serverConversationIds.has(conversationId)) {
      staleRecipeConversationIds.add(conversationId);
    }
  });
  Object.values(state.confirmedRecipeConversationIds).forEach(
    (conversationId) => {
      if (!serverConversationIds.has(conversationId)) {
        staleRecipeConversationIds.add(conversationId);
      }
    }
  );
  const preservedGeneralDraftIds = new Set(
    [state.activeConversationId, state.activeGeneralConversationId].filter(
      (conversationId): conversationId is string => Boolean(conversationId)
    )
  );
  const preservedThreadIds = new Set(
    [
      state.streamingConversationId,
      ...Object.keys(state.pendingHistoryByConversationId),
      ...Object.keys(state.terminalHistoryByConversationId),
    ].filter((conversationId): conversationId is string =>
      Boolean(conversationId)
    )
  );
  const preservedGeneralDrafts = state.conversations.filter(
    (conversation) =>
      conversation.isLocalOnly &&
      !conversation.recipeContext &&
      (preservedGeneralDraftIds.has(conversation.id) ||
        conversation.id in state.pendingHistoryByConversationId) &&
      !serverConversationIds.has(conversation.id)
  );
  const preservedRecipeThreads = state.conversations.filter(
    (conversation) =>
      preservedThreadIds.has(conversation.id) &&
      !serverConversationIds.has(conversation.id)
  );
  const conversations = Array.from(
    new Map(
      [
        ...preservedGeneralDrafts,
        ...preservedRecipeThreads,
        ...serverConversations,
      ].map((conversation) => [conversation.id, conversation])
    ).values()
  ).sort(
    (left, right) =>
      Date.parse(right.lastMessageAt) - Date.parse(left.lastMessageAt)
  );
  const conversationIds = new Set(
    conversations.map((conversation) => conversation.id)
  );
  const generalConversationIds = new Set(
    conversations
      .filter((conversation) => !conversation.recipeContext)
      .map((conversation) => conversation.id)
  );
  const activeConversation = state.conversations.find(
    (conversation) => conversation.id === state.activeConversationId
  );
  const activeRecipeId =
    activeConversation?.recipeContext?.recipeId ??
    Object.entries(state.activeRecipeConversationIds).find(
      ([, conversationId]) => conversationId === state.activeConversationId
    )?.[0];
  const activeConversationId = activeRecipeId
    ? (serverRecipeConversationIds[activeRecipeId] ??
      (preservedThreadIds.has(state.activeConversationId ?? '')
        ? state.activeConversationId
        : null))
    : state.activeConversationId &&
        conversationIds.has(state.activeConversationId)
      ? state.activeConversationId
      : null;
  const confirmedRecipeConversationIds: Record<string, string> =
    Object.fromEntries(
      Object.entries(state.confirmedRecipeConversationIds).filter(
        ([recipeId, conversationId]) =>
          serverRecipeConversationIds[recipeId] === conversationId ||
          (!serverRecipeConversationIds[recipeId] &&
            preservedThreadIds.has(conversationId))
      )
    );
  if (
    activeRecipeId &&
    activeConversationId &&
    serverRecipeConversationIds[activeRecipeId] === activeConversationId
  ) {
    confirmedRecipeConversationIds[activeRecipeId] = activeConversationId;
  }
  const messagesByConversationId = { ...state.messagesByConversationId };
  const hasPreviousMessagesByConversationId = {
    ...state.hasPreviousMessagesByConversationId,
  };
  const oldestServerMessageIdByConversationId = {
    ...state.oldestServerMessageIdByConversationId,
  };
  const pendingHistoryByConversationId = {
    ...state.pendingHistoryByConversationId,
  };
  const terminalHistoryByConversationId = {
    ...state.terminalHistoryByConversationId,
  };
  staleRecipeConversationIds.forEach((conversationId) => {
    if (preservedThreadIds.has(conversationId)) return;
    delete messagesByConversationId[conversationId];
    delete hasPreviousMessagesByConversationId[conversationId];
    delete oldestServerMessageIdByConversationId[conversationId];
    delete pendingHistoryByConversationId[conversationId];
    delete terminalHistoryByConversationId[conversationId];
  });
  if (
    state.streamingConversationId &&
    !preservedThreadIds.has(state.streamingConversationId)
  ) {
    delete pendingHistoryByConversationId[state.streamingConversationId];
    delete terminalHistoryByConversationId[state.streamingConversationId];
  }

  return {
    conversations,
    activeRecipeConversationIds: serverRecipeConversationIds,
    confirmedRecipeConversationIds,
    messagesByConversationId,
    hasPreviousMessagesByConversationId,
    oldestServerMessageIdByConversationId,
    pendingHistoryByConversationId,
    terminalHistoryByConversationId,
    activeConversationId,
    activeGeneralConversationId:
      state.activeGeneralConversationId &&
      generalConversationIds.has(state.activeGeneralConversationId)
        ? state.activeGeneralConversationId
        : state.activeConversationId &&
            generalConversationIds.has(state.activeConversationId)
          ? state.activeConversationId
          : null,
  };
}

function removeRecipeContextState(
  state: ChatState,
  recipeId: string,
  error: string
): Partial<ChatState> {
  const preservedIds = new Set(
    [
      state.streamingConversationId,
      ...Object.keys(state.pendingHistoryByConversationId),
      ...Object.keys(state.terminalHistoryByConversationId),
    ].filter((conversationId): conversationId is string =>
      Boolean(conversationId)
    )
  );
  const inaccessibleIds = new Set(
    state.conversations
      .filter(
        (conversation) =>
          conversation.recipeContext?.recipeId === recipeId &&
          !preservedIds.has(conversation.id)
      )
      .map((conversation) => conversation.id)
  );
  const messagesByConversationId = { ...state.messagesByConversationId };
  const hasPreviousMessagesByConversationId = {
    ...state.hasPreviousMessagesByConversationId,
  };
  const oldestServerMessageIdByConversationId = {
    ...state.oldestServerMessageIdByConversationId,
  };
  const pendingHistoryByConversationId = {
    ...state.pendingHistoryByConversationId,
  };
  const terminalHistoryByConversationId = {
    ...state.terminalHistoryByConversationId,
  };
  inaccessibleIds.forEach((id) => {
    delete messagesByConversationId[id];
    delete hasPreviousMessagesByConversationId[id];
    delete oldestServerMessageIdByConversationId[id];
    delete pendingHistoryByConversationId[id];
    delete terminalHistoryByConversationId[id];
  });
  const confirmedRecipeConversationIds = {
    ...state.confirmedRecipeConversationIds,
  };
  const preservedRecipeId =
    state.conversations.find(
      (conversation) =>
        conversation.recipeContext?.recipeId === recipeId &&
        preservedIds.has(conversation.id)
    )?.id ?? null;
  delete confirmedRecipeConversationIds[recipeId];
  const activeRecipeConversationIds = {
    ...state.activeRecipeConversationIds,
  };
  if (preservedRecipeId) {
    activeRecipeConversationIds[recipeId] = preservedRecipeId;
  } else {
    delete activeRecipeConversationIds[recipeId];
  }

  return {
    conversations: state.conversations.filter(
      (conversation) => !inaccessibleIds.has(conversation.id)
    ),
    messagesByConversationId,
    hasPreviousMessagesByConversationId,
    oldestServerMessageIdByConversationId,
    pendingHistoryByConversationId,
    terminalHistoryByConversationId,
    activeRecipeConversationIds,
    confirmedRecipeConversationIds,
    // Keep the remembered general selection separate, but do not display it
    // as a success-shaped fallback for a failed contextual open.
    activeConversationId: preservedRecipeId ?? null,
    error,
  };
}

function isConfirmedInaccessible(error: unknown): boolean {
  return (
    error instanceof ApiErrorImpl &&
    (error.status === 403 || error.status === 404)
  );
}

function cancelInaccessibleRecipeStream(recipeId: string): void {
  const state = useChatStore.getState();
  const streamingConversation = state.conversations.find(
    (conversation) => conversation.id === state.streamingConversationId
  );
  if (streamingConversation?.recipeContext?.recipeId === recipeId) {
    state.cancelPendingAssistantReply();
  }
}

/**
 * Formats a snake_case tool name into a friendly display string.
 * e.g., "search_recipes" -> "Searching recipes..."
 *       "get_meal_plan_history" -> "Analyzing meal history..."
 */
export function formatToolName(toolName: string): string {
  const toolNameMap: Record<string, string> = {
    get_meal_plan_history: 'Analyzing meal history...',
    search_recipes: 'Searching recipes...',
    get_daily_weather: 'Checking forecast...',
    web_search: 'Searching the web...',
    fetch_url_as_markdown: 'Reading web page...',
    suggest_recipe: 'Creating recipe draft...',
    propose_meal_for_day: 'Proposing meal...',
    update_user_memory: 'Updating memory...',
    final_result: 'Finalizing response...',
  };

  return toolNameMap[toolName] || `Using ${toolName}...`;
}

export const useChatStore = create<ChatState>()(
  persist(
    (set, get) => ({
      hasHydrated: false,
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
      accountId: useAuthStore.getState().user?.id ?? null,
      error: null,
      _abortController: null,

      loadConversations: async () => {
        const generation = chatSessionGeneration;
        set({ isLoading: true, error: null });
        try {
          const response = await fetchConversations();
          if (generation !== chatSessionGeneration) return;
          const conversations = normalizeConversationSummaries(
            response.conversations
          );
          set((state) =>
            reconcileLoadedConversationState(state, conversations)
          );
        } catch (err) {
          if (generation !== chatSessionGeneration) return;
          logger.error('Failed to load conversations:', err);
          set({ error: 'Failed to load conversations' });
        } finally {
          if (generation === chatSessionGeneration) set({ isLoading: false });
        }
      },

      loadMessages: async (conversationId: string) => {
        if (get().streamingConversationId === conversationId) return;
        const generation = chatSessionGeneration;
        const messagesAtRequest =
          get().messagesByConversationId[conversationId];
        set({ isLoading: true, error: null });
        try {
          const response = await fetchMessages(
            conversationId,
            MAX_MESSAGES_PER_CONVERSATION
          );
          if (generation !== chatSessionGeneration) return;
          const messages: Message[] = response.messages.map((m) => {
            const blocks = m.content_blocks as ChatContentBlock[];

            // Extract plain text content for user messages (stored as content_blocks with type: "text")
            let content: string | undefined;
            if (
              m.role === 'user' &&
              blocks.length > 0 &&
              blocks[0].type === 'text'
            ) {
              content = blocks[0].text;
            }

            return {
              id: m.id,
              conversationId,
              role: m.role as ChatRole,
              content,
              blocks,
              createdAt: m.created_at,
            };
          });
          set((state) => {
            if (
              state.streamingConversationId === conversationId ||
              state.messagesByConversationId[conversationId] !==
                messagesAtRequest
            ) {
              return {};
            }
            const pendingId =
              state.pendingHistoryByConversationId[conversationId];
            const terminalHistory =
              state.terminalHistoryByConversationId[conversationId] ?? [];
            const reconciled =
              conversationId in state.pendingHistoryByConversationId
                ? reconcileStreamHistory(
                    messagesAtRequest ?? [],
                    messages,
                    pendingId ?? null,
                    terminalHistory,
                    true,
                    response.has_more
                  )
                : reconcileStreamHistory(
                    messagesAtRequest ?? [],
                    messages,
                    null,
                    terminalHistory,
                    false,
                    response.has_more
                  );
            if (!reconciled) return {};
            const pendingHistoryByConversationId = {
              ...state.pendingHistoryByConversationId,
            };
            delete pendingHistoryByConversationId[conversationId];
            const oldestServerMessageIdByConversationId = {
              ...state.oldestServerMessageIdByConversationId,
            };
            if (messages[0]) {
              oldestServerMessageIdByConversationId[conversationId] =
                messages[0].id;
            } else {
              delete oldestServerMessageIdByConversationId[conversationId];
            }
            return {
              pendingHistoryByConversationId,
              terminalHistoryByConversationId:
                terminalHistory.length > 0
                  ? {
                      ...state.terminalHistoryByConversationId,
                      [conversationId]: reconciled.terminalHistory,
                    }
                  : state.terminalHistoryByConversationId,
              messagesByConversationId: {
                ...state.messagesByConversationId,
                [conversationId]: reconciled.messages,
              },
              hasPreviousMessagesByConversationId: {
                ...state.hasPreviousMessagesByConversationId,
                [conversationId]: response.has_more,
              },
              oldestServerMessageIdByConversationId,
            };
          });
        } catch (err) {
          if (generation !== chatSessionGeneration) return;
          logger.error('Failed to load messages:', err);
          set({ error: 'Failed to load messages' });
        } finally {
          if (generation === chatSessionGeneration) set({ isLoading: false });
        }
      },

      loadMoreMessages: async (conversationId: string) => {
        const generation = chatSessionGeneration;
        const hasCurrentCursor = () => {
          const state = get();
          const cursor =
            state.oldestServerMessageIdByConversationId[conversationId];
          return (
            cursor &&
            state.messagesByConversationId[conversationId]?.some(
              (message) => message.id === cursor && !message.isLocalOnly
            )
          );
        };
        if (!hasCurrentCursor()) {
          await get().loadMessages(conversationId);
          if (generation !== chatSessionGeneration) return;
        }
        const oldestMessageId =
          get().oldestServerMessageIdByConversationId[conversationId];
        if (!oldestMessageId || !hasCurrentCursor()) {
          set({ error: 'Unable to load older messages. Please try again.' });
          return;
        }
        if (!get().hasPreviousMessagesByConversationId[conversationId]) return;

        set({ isLoading: true, error: null });
        try {
          const response = await fetchMessages(
            conversationId,
            MAX_MESSAGES_PER_CONVERSATION,
            oldestMessageId
          );
          if (generation !== chatSessionGeneration) return;
          const olderMessages: Message[] = response.messages.map((m) => {
            const blocks = m.content_blocks as ChatContentBlock[];

            let content: string | undefined;
            if (
              m.role === 'user' &&
              blocks.length > 0 &&
              blocks[0].type === 'text'
            ) {
              content = blocks[0].text;
            }

            return {
              id: m.id,
              conversationId,
              role: m.role as ChatRole,
              content,
              blocks,
              createdAt: m.created_at,
            };
          });
          set((state) => {
            if (
              state.oldestServerMessageIdByConversationId[conversationId] !==
              oldestMessageId
            )
              return {};
            const terminalHistory =
              state.terminalHistoryByConversationId[conversationId] ?? [];
            const localTerminalIds = new Set(
              terminalHistory.flatMap((terminal) => [
                terminal.user.id,
                terminal.assistant.id,
              ])
            );
            const existing = (
              state.messagesByConversationId[conversationId] ?? []
            ).filter(
              (message) =>
                !(message.isLocalOnly && localTerminalIds.has(message.id))
            );
            const messages = [...olderMessages, ...existing];
            const reconciled = reconcileStreamHistory(
              [],
              messages,
              null,
              terminalHistory,
              false,
              response.has_more
            );
            if (!reconciled) return {};
            return {
              messagesByConversationId: {
                ...state.messagesByConversationId,
                [conversationId]: reconciled.messages,
              },
              terminalHistoryByConversationId: terminalHistory.length
                ? {
                    ...state.terminalHistoryByConversationId,
                    [conversationId]: reconciled.terminalHistory,
                  }
                : state.terminalHistoryByConversationId,
              hasPreviousMessagesByConversationId: {
                ...state.hasPreviousMessagesByConversationId,
                [conversationId]: response.has_more,
              },
              oldestServerMessageIdByConversationId: {
                ...state.oldestServerMessageIdByConversationId,
                ...(olderMessages[0]
                  ? { [conversationId]: olderMessages[0].id }
                  : {}),
              },
            };
          });
        } catch (err) {
          if (generation !== chatSessionGeneration) return;
          logger.error('Failed to load older messages:', err);
          set({ error: 'Failed to load older messages' });
        } finally {
          if (generation === chatSessionGeneration) set({ isLoading: false });
        }
      },

      createConversation: async (title?: string) => {
        recipeResumeRequestSequence += 1;
        // Create a local conversation optimistically
        // The backend will create the real one on first message
        const now = getNowIso();

        // Generate title with user's local timezone if not provided
        const conversationTitle =
          title ||
          new Intl.DateTimeFormat(undefined, {
            month: 'short',
            day: 'numeric',
            year: 'numeric',
            hour: 'numeric',
            minute: '2-digit',
            hour12: true,
          }).format(new Date());

        const newConversation: Conversation = {
          id: createId(),
          title: conversationTitle,
          createdAt: now,
          lastMessageAt: now,
          isLocalOnly: true,
        };

        set((state) => ({
          conversations: [newConversation, ...state.conversations],
          activeConversationId: newConversation.id,
          activeGeneralConversationId: newConversation.id,
          messagesByConversationId: {
            ...state.messagesByConversationId,
            [newConversation.id]: [],
          },
        }));
      },

      resumeRecipeConversation: async (recipeId: string) => {
        const requestSequence = ++recipeResumeRequestSequence;
        set((state) => {
          const confirmedRecipeConversationIds = {
            ...state.confirmedRecipeConversationIds,
          };
          const activeConversation = state.conversations.find(
            (conversation) => conversation.id === state.activeConversationId
          );
          const pendingRecipeConversation = state.conversations.find(
            (conversation) =>
              conversation.recipeContext?.recipeId === recipeId &&
              state.confirmedRecipeConversationIds[recipeId] ===
                conversation.id &&
              (state.streamingConversationId === conversation.id ||
                conversation.id in state.pendingHistoryByConversationId ||
                conversation.id in state.terminalHistoryByConversationId)
          );
          const hasLocalReply =
            state.streamingConversationId === state.activeConversationId ||
            (state.activeConversationId !== null &&
              state.activeConversationId in
                state.pendingHistoryByConversationId) ||
            Boolean(pendingRecipeConversation);
          const isLocalCurrentRecipe =
            hasLocalReply &&
            (pendingRecipeConversation?.recipeContext?.recipeId === recipeId ||
              (activeConversation?.recipeContext?.recipeId === recipeId &&
                state.confirmedRecipeConversationIds[recipeId] ===
                  activeConversation.id));
          if (!isLocalCurrentRecipe) {
            delete confirmedRecipeConversationIds[recipeId];
          } else if (pendingRecipeConversation) {
            confirmedRecipeConversationIds[recipeId] =
              pendingRecipeConversation.id;
          }
          return {
            isLoading: true,
            error: null,
            confirmedRecipeConversationIds,
            activeConversationId:
              pendingRecipeConversation?.id ?? state.activeConversationId,
            activeRecipeConversationIds: pendingRecipeConversation
              ? {
                  ...state.activeRecipeConversationIds,
                  [recipeId]: pendingRecipeConversation.id,
                }
              : state.activeRecipeConversationIds,
          };
        });
        try {
          // The server is authoritative even when persisted state names a
          // different conversation for this recipe.
          const summary = await enqueueRecipeSelection(recipeId, () =>
            apiResumeRecipeConversation(recipeId)
          );
          if (requestSequence !== recipeResumeRequestSequence) return;
          set((state) => ({
            conversations: mergeConversationSummary(
              state.conversations,
              summary
            ),
            activeConversationId: summary.id,
            activeRecipeConversationIds: {
              ...state.activeRecipeConversationIds,
              [recipeId]: summary.id,
            },
            confirmedRecipeConversationIds: {
              ...state.confirmedRecipeConversationIds,
              [recipeId]: summary.id,
            },
          }));
          await get().loadMessages(summary.id);
        } catch (err) {
          if (requestSequence !== recipeResumeRequestSequence) return;
          logger.error('Failed to resume recipe conversation:', err);
          if (isConfirmedInaccessible(err)) {
            cancelInaccessibleRecipeStream(recipeId);
            set((state) =>
              removeRecipeContextState(
                state,
                recipeId,
                'This recipe conversation is no longer available. Return to the recipe and try again.'
              )
            );
          } else {
            set({
              error:
                'Unable to resume this recipe conversation. Please try again.',
            });
          }
        } finally {
          if (requestSequence === recipeResumeRequestSequence) {
            set({ isLoading: false });
          }
        }
      },

      createRecipeConversation: (recipeId: string) => {
        // Repeated clicks for the same recipe share the in-flight create
        // instead of creating extra empty threads.
        if (
          pendingRecipeCreate?.recipeId === recipeId &&
          pendingRecipeCreate.requestSequence === recipeResumeRequestSequence
        ) {
          return pendingRecipeCreate.promise;
        }

        const requestSequence = ++recipeResumeRequestSequence;
        const isLatestRequest = () =>
          requestSequence === recipeResumeRequestSequence;
        const promise = (async () => {
          set({ isLoading: true, error: null });
          try {
            const summary = await enqueueRecipeSelection(recipeId, () =>
              apiCreateRecipeConversation(recipeId)
            );
            if (!isLatestRequest()) return;
            set((state) => ({
              conversations: mergeConversationSummary(
                state.conversations,
                summary
              ),
              activeConversationId: summary.id,
              activeRecipeConversationIds: {
                ...state.activeRecipeConversationIds,
                [recipeId]: summary.id,
              },
              confirmedRecipeConversationIds: {
                ...state.confirmedRecipeConversationIds,
                [recipeId]: summary.id,
              },
              messagesByConversationId: {
                ...state.messagesByConversationId,
                [summary.id]: [],
              },
              hasPreviousMessagesByConversationId: {
                ...state.hasPreviousMessagesByConversationId,
                [summary.id]: false,
              },
            }));
          } catch (err) {
            if (!isLatestRequest()) return;
            logger.error('Failed to create recipe conversation:', err);
            if (isConfirmedInaccessible(err)) {
              cancelInaccessibleRecipeStream(recipeId);
              set((state) =>
                removeRecipeContextState(
                  state,
                  recipeId,
                  'Unable to create a conversation for this recipe. Return to the recipe and try again.'
                )
              );
            } else {
              set({
                error:
                  'Unable to create a conversation for this recipe. Please try again.',
              });
            }
          } finally {
            if (isLatestRequest()) {
              set({ isLoading: false });
            }
            if (pendingRecipeCreate?.requestSequence === requestSequence) {
              pendingRecipeCreate = null;
            }
          }
        })();
        pendingRecipeCreate = { recipeId, requestSequence, promise };
        return promise;
      },

      switchConversation: async (id: string) => {
        const requestSequence = ++recipeResumeRequestSequence;
        const isLatestRequest = () =>
          requestSequence === recipeResumeRequestSequence;
        const conversation = get().conversations.find(
          (candidate) => candidate.id === id
        );
        const recipeId = conversation?.recipeContext?.recipeId;

        if (recipeId) {
          set({ isLoading: true, error: null });
          try {
            // Selecting contextual history is a server mutation and must
            // complete before its messages become active.
            const summary = await enqueueRecipeSelection(recipeId, () =>
              apiSelectRecipeConversation(id)
            );
            if (!isLatestRequest()) return false;
            set((state) => ({
              conversations: mergeConversationSummary(
                state.conversations,
                summary
              ),
              activeConversationId: summary.id,
              activeRecipeConversationIds: {
                ...state.activeRecipeConversationIds,
                [recipeId]: summary.id,
              },
              confirmedRecipeConversationIds: {
                ...state.confirmedRecipeConversationIds,
                [recipeId]: summary.id,
              },
            }));
          } catch (err) {
            if (!isLatestRequest()) return false;
            logger.error('Failed to select recipe conversation:', err);
            if (isConfirmedInaccessible(err)) {
              if (
                get().streamingConversationId &&
                get().streamingConversationId !== id &&
                get().conversations.some(
                  (candidate) =>
                    candidate.id === get().streamingConversationId &&
                    candidate.recipeContext?.recipeId === recipeId
                )
              ) {
                set({
                  error:
                    'Unable to select this recipe conversation. Please try again.',
                });
                return false;
              }
              cancelInaccessibleRecipeStream(recipeId);
              set((state) => {
                const removed = removeRecipeContextState(
                  state,
                  recipeId,
                  'This recipe conversation is no longer available. Return to the recipe and try again.'
                );
                // A failed selection leaves the previous thread in place
                // unless it belonged to the inaccessible recipe.
                const previousStillAvailable = removed.conversations?.some(
                  (candidate) => candidate.id === state.activeConversationId
                );
                return previousStillAvailable
                  ? {
                      ...removed,
                      activeConversationId: state.activeConversationId,
                    }
                  : removed;
              });
            } else {
              set({
                error:
                  'Unable to select this recipe conversation. Please try again.',
              });
            }
            return false;
          } finally {
            if (isLatestRequest()) {
              set({ isLoading: false });
            }
          }
        } else {
          set({
            activeConversationId: id,
            activeGeneralConversationId: id,
            error: null,
          });
        }
        // Always reload from server to ensure consistency across devices.
        // Cached messages remain visible while the fresh load completes.
        await get().loadMessages(id);
        return isLatestRequest();
      },

      deleteConversation: async (id: string) => {
        const generation = chatSessionGeneration;
        set({ isLoading: true, error: null });
        let deletedOnServer = false;
        if (get().streamingConversationId === id) {
          get().cancelPendingAssistantReply();
        }
        const deletedConversation = get().conversations.find(
          (conversation) => conversation.id === id
        );
        const deletedRecipeId = deletedConversation?.recipeContext?.recipeId;
        const wasActive = get().activeConversationId === id;
        try {
          try {
            await apiDeleteConversation(id);
          } catch (err) {
            if (!(err instanceof ApiErrorImpl && err.status === 404)) throw err;
          }
          if (generation !== chatSessionGeneration) return;
          deletedOnServer = true;
          if (get().streamingConversationId === id) {
            get().cancelPendingAssistantReply();
          }
          set((state) => {
            const { [id]: _pending, ...pendingHistoryByConversationId } =
              state.pendingHistoryByConversationId;
            const { [id]: _terminal, ...terminalHistoryByConversationId } =
              state.terminalHistoryByConversationId;
            const { [id]: _messages, ...messagesByConversationId } =
              state.messagesByConversationId;
            const {
              [id]: _pagination,
              ...hasPreviousMessagesByConversationId
            } = state.hasPreviousMessagesByConversationId;
            const { [id]: _cursor, ...oldestServerMessageIdByConversationId } =
              state.oldestServerMessageIdByConversationId;
            const activeRecipeConversationIds = {
              ...state.activeRecipeConversationIds,
            };
            const confirmedRecipeConversationIds = {
              ...state.confirmedRecipeConversationIds,
            };
            if (deletedRecipeId) {
              if (activeRecipeConversationIds[deletedRecipeId] === id)
                delete activeRecipeConversationIds[deletedRecipeId];
              if (confirmedRecipeConversationIds[deletedRecipeId] === id)
                delete confirmedRecipeConversationIds[deletedRecipeId];
            }
            return {
              pendingHistoryByConversationId,
              terminalHistoryByConversationId,
              messagesByConversationId,
              hasPreviousMessagesByConversationId,
              oldestServerMessageIdByConversationId,
              activeRecipeConversationIds,
              confirmedRecipeConversationIds,
              conversations: deletedRecipeId
                ? state.conversations.filter(
                    (conversation) => conversation.id !== id
                  )
                : state.conversations,
            };
          });

          if (deletedRecipeId) {
            recipeResumeRequestSequence += 1;
            const resumedConversation = wasActive
              ? await apiResumeRecipeConversation(deletedRecipeId)
              : null;
            if (generation !== chatSessionGeneration) return;
            const response = await fetchConversations();
            if (generation !== chatSessionGeneration) return;
            let conversations = normalizeConversationSummaries(
              response.conversations
            );
            if (resumedConversation) {
              conversations = mergeConversationSummary(
                conversations,
                resumedConversation
              );
            }
            const currentRecipeConversation = resumedConversation
              ? toConversation(resumedConversation)
              : conversations.find(
                  (conversation) =>
                    conversation.recipeContext?.recipeId === deletedRecipeId &&
                    conversation.recipeContext.isCurrent
                );

            set((state) => {
              const reconciled = reconcileLoadedConversationState(
                state,
                conversations
              );
              const { [id]: _removedMessages, ...messagesByConversationId } =
                state.messagesByConversationId;
              const {
                [id]: _removedPagination,
                ...hasPreviousMessagesByConversationId
              } = state.hasPreviousMessagesByConversationId;
              const {
                [id]: _removedCursor,
                ...oldestServerMessageIdByConversationId
              } = state.oldestServerMessageIdByConversationId;
              const {
                [id]: _removedPendingHistory,
                ...pendingHistoryByConversationId
              } = state.pendingHistoryByConversationId;
              const {
                [id]: _removedTerminalHistory,
                ...terminalHistoryByConversationId
              } = state.terminalHistoryByConversationId;

              return {
                ...reconciled,
                activeConversationId: wasActive
                  ? (currentRecipeConversation?.id ?? null)
                  : reconciled.activeConversationId,
                confirmedRecipeConversationIds:
                  wasActive && currentRecipeConversation
                    ? {
                        ...state.confirmedRecipeConversationIds,
                        [deletedRecipeId]: currentRecipeConversation.id,
                      }
                    : state.confirmedRecipeConversationIds,
                messagesByConversationId,
                hasPreviousMessagesByConversationId,
                oldestServerMessageIdByConversationId,
                pendingHistoryByConversationId,
                terminalHistoryByConversationId,
              };
            });

            if (wasActive && currentRecipeConversation) {
              await get().loadMessages(currentRecipeConversation.id);
            }
            return;
          }

          let nextActiveConversationId: string | null = null;
          let shouldCreateGeneralConversation = false;
          set((state) => {
            const updatedConversations = state.conversations.filter(
              (c) => c.id !== id
            );
            const remainingGeneralConversation =
              updatedConversations.find(
                (conversation) => !conversation.recipeContext
              ) ?? null;
            const { [id]: _removedMessages, ...messagesByConversationId } =
              state.messagesByConversationId;
            const {
              [id]: _removedPagination,
              ...hasPreviousMessagesByConversationId
            } = state.hasPreviousMessagesByConversationId;
            const {
              [id]: _removedCursor,
              ...oldestServerMessageIdByConversationId
            } = state.oldestServerMessageIdByConversationId;
            const {
              [id]: _removedPendingHistory,
              ...pendingHistoryByConversationId
            } = state.pendingHistoryByConversationId;
            const {
              [id]: _removedTerminalHistory,
              ...terminalHistoryByConversationId
            } = state.terminalHistoryByConversationId;
            const activeGeneralConversationId =
              state.activeGeneralConversationId === id
                ? (remainingGeneralConversation?.id ?? null)
                : state.activeGeneralConversationId;
            nextActiveConversationId =
              state.activeConversationId === id
                ? activeGeneralConversationId
                : state.activeConversationId;
            shouldCreateGeneralConversation =
              state.activeConversationId === id &&
              nextActiveConversationId === null;

            return {
              conversations: updatedConversations,
              messagesByConversationId,
              hasPreviousMessagesByConversationId,
              oldestServerMessageIdByConversationId,
              pendingHistoryByConversationId,
              terminalHistoryByConversationId,
              activeConversationId: nextActiveConversationId,
              activeGeneralConversationId,
            };
          });

          if (shouldCreateGeneralConversation) {
            await get().createConversation();
          }
        } catch (err) {
          if (generation !== chatSessionGeneration) return;
          logger.error('Failed to delete conversation:', err);
          if (deletedOnServer && deletedRecipeId) {
            set((state) =>
              removeRecipeContextState(
                state,
                deletedRecipeId,
                'The conversation was deleted, but recipe conversations could not be refreshed. Return to the recipe and try again.'
              )
            );
            return;
          }
          set({ error: 'Failed to delete conversation' });
          throw err;
        } finally {
          if (generation === chatSessionGeneration) set({ isLoading: false });
        }
      },

      sendMessage: async (text: string) => {
        const generation = chatSessionGeneration;
        const trimmed = text.trim();
        if (!trimmed) return;

        const userId = useAuthStore.getState().user?.id;
        if (!userId || get().accountId !== userId || !get().hasHydrated) {
          set({ error: 'Your account is still loading. Please try again.' });
          return;
        }
        if (get()._abortController || get().isStreaming) return;

        // Create conversation if needed
        if (!get().activeConversationId) {
          await get().createConversation();
        }
        if (generation !== chatSessionGeneration) return;

        const conversationId = get().activeConversationId;
        if (!conversationId) return;
        const requestTelemetry = createProductTelemetryRequestMetadata({
          featureName: 'assistant',
          conversationId,
        });
        const streamStartedAt = Date.now();
        const startedToolNames: string[] = [];
        let streamCompleted = false;
        let streamErrored = false;
        let streamCancelled = false;
        let streamFinalized = false;

        emitProductTelemetryEvent(
          'assistant_message_started',
          requestTelemetry,
          {
            streamed: true,
            success: true,
          }
        );

        const now = getNowIso();
        const userMessage: Message = {
          id: createId(),
          conversationId,
          role: 'user',
          content: trimmed,
          createdAt: now,
        };

        // Create placeholder for assistant response
        const assistantMessageId = createId();
        const assistantMessage: Message = {
          id: assistantMessageId,
          conversationId,
          role: 'assistant',
          blocks: [],
          createdAt: now,
          isStreaming: true,
          isLocalOnly: true,
        };

        set((state) => {
          const nextMessages = capMessages([
            ...(state.messagesByConversationId[conversationId] ?? []),
            userMessage,
            assistantMessage,
          ]);

          return {
            isStreaming: true,
            streamingMessageId: assistantMessageId,
            streamingConversationId: conversationId,
            pendingHistoryByConversationId: {
              ...state.pendingHistoryByConversationId,
              [conversationId]: null,
            },
            terminalHistoryByConversationId: {
              ...state.terminalHistoryByConversationId,
              ...(state.terminalHistoryByConversationId[conversationId]
                ? {
                    [conversationId]: state.terminalHistoryByConversationId[
                      conversationId
                    ].map((terminal) =>
                      !terminal.serverUserId &&
                      !terminal.serverAssistantId &&
                      terminal.assistant.isLocalOnly !== false &&
                      !terminal.nextServerAssistantId &&
                      terminal.user.content === trimmed
                        ? { ...terminal, ambiguous: true }
                        : terminal
                    ),
                  }
                : {}),
            },
            error: null,
            messagesByConversationId: {
              ...state.messagesByConversationId,
              [conversationId]: nextMessages,
            },
            conversations: state.conversations.map((c) =>
              c.id === conversationId ? { ...c, lastMessageAt: now } : c
            ),
          };
        });

        // Accumulated text for building TextBlock
        let accumulatedText = '';
        let serverMessageId: string | undefined;
        const isStreamInactive = () =>
          generation !== chatSessionGeneration ||
          streamFinalized ||
          storeAbortController.signal.aborted;
        const finalizeStreamingState = (options?: {
          errorDetail?: string;
          messageId?: string;
        }) => {
          if (isStreamInactive()) return;
          streamFinalized = true;
          set((state) => {
            const messages =
              state.messagesByConversationId[conversationId] ?? [];
            const targetMessageId = options?.messageId ?? serverMessageId;
            const updatedMessages = messages.map((message) => {
              if (
                message.id === assistantMessageId ||
                (targetMessageId && message.id === targetMessageId)
              ) {
                return {
                  ...message,
                  id: targetMessageId || message.id,
                  isLocalOnly: targetMessageId ? false : message.isLocalOnly,
                  isStreaming: false,
                  statusText: undefined,
                  streamError: options?.errorDetail,
                };
              }

              return message;
            });
            const terminalHistoryByConversationId = options?.errorDetail
              ? (() => {
                  const terminalHistory = [
                    ...(state.terminalHistoryByConversationId[conversationId] ??
                      []),
                  ].map((terminal) =>
                    targetMessageId &&
                    !terminal.serverUserId &&
                    !terminal.nextServerAssistantId
                      ? { ...terminal, nextServerAssistantId: targetMessageId }
                      : terminal
                  );
                  const localAssistant =
                    updatedMessages.find(
                      (message) =>
                        message.role === 'assistant' &&
                        (message.id === assistantMessageId ||
                          (targetMessageId !== undefined &&
                            message.id === targetMessageId))
                    ) ?? null;
                  const localUserIndex = updatedMessages
                    .map((message) => message.role)
                    .lastIndexOf('user');
                  const localUser =
                    localUserIndex >= 0
                      ? updatedMessages[localUserIndex]
                      : null;
                  if (localAssistant && localUser) {
                    terminalHistory.push({
                      user: localUser,
                      assistant: localAssistant,
                      previousMessageId: previousHistoryAnchor(
                        updatedMessages,
                        localUserIndex,
                        terminalHistory
                      ),
                      ambiguous: terminalHistory.some(
                        (terminal) =>
                          terminal.ambiguous &&
                          terminal.user.content === localUser.content &&
                          !terminal.serverUserId
                      ),
                    });
                  }
                  return {
                    ...state.terminalHistoryByConversationId,
                    [conversationId]: terminalHistory.slice(
                      -MAX_TERMINAL_TURNS_PER_CONVERSATION
                    ),
                  };
                })()
              : targetMessageId &&
                  state.terminalHistoryByConversationId[conversationId]
                ? {
                    ...state.terminalHistoryByConversationId,
                    [conversationId]: state.terminalHistoryByConversationId[
                      conversationId
                    ].map((terminal) =>
                      terminal.serverUserId || terminal.nextServerAssistantId
                        ? terminal
                        : {
                            ...terminal,
                            nextServerAssistantId: targetMessageId,
                          }
                    ),
                  }
                : state.terminalHistoryByConversationId;

            return {
              isStreaming: false,
              streamingMessageId: null,
              streamingConversationId: null,
              _abortController: null,
              pendingHistoryByConversationId: {
                ...state.pendingHistoryByConversationId,
                [conversationId]: options?.errorDetail
                  ? null
                  : (targetMessageId ?? null),
              },
              terminalHistoryByConversationId,
              messagesByConversationId: {
                ...state.messagesByConversationId,
                [conversationId]: updatedMessages,
              },
            };
          });
        };

        // Create and expose the AbortController before streaming begins so
        // cancelPendingAssistantReply() can abort the in-flight request.
        const storeAbortController = new AbortController();
        storeAbortController.signal.addEventListener(
          'abort',
          () => {
            streamCancelled = true;
            if (!streamCompleted && !streamErrored) {
              emitProductTelemetryEvent(
                'assistant_message_failed',
                requestTelemetry,
                {
                  success: false,
                  cancelled: true,
                  streamed: true,
                  latency_ms: getTelemetryLatencyMs(streamStartedAt),
                  error_type: 'cancelled',
                  tool_count: startedToolNames.length,
                  tool_names: startedToolNames.slice(0, 10),
                }
              );
            }
          },
          { once: true }
        );
        set({ _abortController: storeAbortController });

        // Stream the response
        // Get the conversation title to pass to backend for new conversations
        const conversation = get().conversations.find(
          (c) => c.id === conversationId
        );
        const confirmConversation = () => {
          set((state) => ({
            conversations: state.conversations.map((item) =>
              item.id === conversationId && item.isLocalOnly
                ? { ...item, isLocalOnly: false }
                : item
            ),
          }));
        };
        await streamChatMessage(
          conversationId,
          trimmed,
          {
            onDelta: (delta, messageId) => {
              if (isStreamInactive()) return;
              accumulatedText += delta;
              if (messageId && !serverMessageId) {
                serverMessageId = messageId;
              }
              if (messageId) confirmConversation();
              set((state) => {
                const messages =
                  state.messagesByConversationId[conversationId] ?? [];
                const updatedMessages = messages.map((m) => {
                  if (m.id === assistantMessageId || m.id === messageId) {
                    // Update text block while preserving non-text blocks
                    // (recipe cards, meal proposals, etc. added via blocks.append)
                    const textBlock: ChatContentBlock = {
                      type: 'text',
                      text: accumulatedText,
                    };
                    const existingNonTextBlocks = (m.blocks ?? []).filter(
                      (b) => b.type !== 'text'
                    );
                    return {
                      ...m,
                      id: messageId || m.id,
                      isLocalOnly: messageId ? false : m.isLocalOnly,
                      blocks: [textBlock, ...existingNonTextBlocks],
                      isStreaming: true,
                    };
                  }
                  return m;
                });
                return {
                  streamingMessageId: messageId || state.streamingMessageId,
                  messagesByConversationId: {
                    ...state.messagesByConversationId,
                    [conversationId]: updatedMessages,
                  },
                };
              });
            },

            onBlocksAppend: (blocks, messageId) => {
              if (isStreamInactive()) return;
              if (messageId && !serverMessageId) {
                serverMessageId = messageId;
              }
              if (messageId) confirmConversation();
              set((state) => {
                const messages =
                  state.messagesByConversationId[conversationId] ?? [];
                const updatedMessages = messages.map((m) => {
                  if (m.id === assistantMessageId || m.id === messageId) {
                    return {
                      ...m,
                      id: messageId || m.id,
                      isLocalOnly: messageId ? false : m.isLocalOnly,
                      blocks: [...(m.blocks ?? []), ...blocks],
                      isStreaming: true,
                    };
                  }
                  return m;
                });
                return {
                  streamingMessageId: messageId || state.streamingMessageId,
                  messagesByConversationId: {
                    ...state.messagesByConversationId,
                    [conversationId]: updatedMessages,
                  },
                };
              });
            },

            onComplete: (messageId) => {
              if (isStreamInactive()) return;
              if (messageId) serverMessageId = messageId;
              if (messageId) confirmConversation();
              if (!streamCompleted && !streamErrored && !streamCancelled) {
                streamCompleted = true;
                emitProductTelemetryEvent(
                  'assistant_message_completed',
                  requestTelemetry,
                  {
                    success: true,
                    latency_ms: getTelemetryLatencyMs(streamStartedAt),
                    streamed: true,
                    tool_count: startedToolNames.length,
                    tool_names: startedToolNames.slice(0, 10),
                  }
                );
              }
              set((state) => {
                const messages =
                  state.messagesByConversationId[conversationId] ?? [];
                const updatedMessages = messages.map((m) => {
                  if (m.id === assistantMessageId || m.id === messageId) {
                    return {
                      ...m,
                      id: messageId || m.id,
                      isLocalOnly: messageId ? false : m.isLocalOnly,
                    };
                  }
                  return m;
                });
                return {
                  streamingMessageId: messageId || state.streamingMessageId,
                  messagesByConversationId: {
                    ...state.messagesByConversationId,
                    [conversationId]: updatedMessages,
                  },
                };
              });
              finalizeStreamingState({ messageId });
            },

            onError: (errorCode, detail, messageId) => {
              if (isStreamInactive() || streamCompleted || streamErrored)
                return;
              if (messageId) {
                serverMessageId = messageId;
                confirmConversation();
              }
              logger.error(`Chat stream error: ${errorCode} - ${detail}`);
              if (!streamErrored && !streamCancelled) {
                streamErrored = true;
                emitProductTelemetryEvent(
                  'assistant_message_failed',
                  requestTelemetry,
                  {
                    success: false,
                    streamed: true,
                    latency_ms: getTelemetryLatencyMs(streamStartedAt),
                    error_type:
                      errorCode || classifyTelemetryError(new Error(detail)),
                    tool_count: startedToolNames.length,
                    tool_names: startedToolNames.slice(0, 10),
                  }
                );
              }
              finalizeStreamingState({ errorDetail: detail, messageId });
            },

            onDone: () => {
              if (isStreamInactive()) return;
              confirmConversation();
              if (!streamCompleted && !streamErrored && !streamCancelled) {
                streamCompleted = true;
                emitProductTelemetryEvent(
                  'assistant_message_completed',
                  requestTelemetry,
                  {
                    success: true,
                    streamed: true,
                    latency_ms: getTelemetryLatencyMs(streamStartedAt),
                    tool_count: startedToolNames.length,
                    tool_names: startedToolNames.slice(0, 10),
                  }
                );
              }
              finalizeStreamingState();
            },

            onStatus: (status, detail, messageId) => {
              if (isStreamInactive()) return;
              if (messageId) {
                serverMessageId = messageId;
                confirmConversation();
              }
              logger.debug(`Chat status: ${status} - ${detail ?? ''}`);
              // Update the streaming message's status text
              const streamingMsgId = get().streamingMessageId;
              if (conversationId && streamingMsgId) {
                set((state) => {
                  const messages =
                    state.messagesByConversationId[conversationId] ?? [];
                  const updatedMessages = messages.map((m) =>
                    m.id === streamingMsgId
                      ? {
                          ...m,
                          id: messageId || m.id,
                          isLocalOnly: messageId ? false : m.isLocalOnly,
                          statusText: detail ?? status,
                        }
                      : m
                  );
                  return {
                    streamingMessageId: messageId || state.streamingMessageId,
                    messagesByConversationId: {
                      ...state.messagesByConversationId,
                      [conversationId]: updatedMessages,
                    },
                  };
                });
              }
            },

            onToolStarted: (toolName, data) => {
              if (isStreamInactive()) return;
              logger.debug(`Tool started: ${toolName}`, data);
              startedToolNames.push(toolName);
              if (toolName === 'search_recipes' || toolName === 'web_search') {
                emitProductTelemetryEvent(
                  'recipe_search_submitted',
                  requestTelemetry,
                  {
                    success: true,
                    streamed: true,
                    tool_names: [toolName],
                    tool_count: 1,
                  }
                );
              }
              emitProductTelemetryEvent(
                'assistant_tool_started',
                requestTelemetry,
                {
                  success: true,
                  tool_names: [toolName],
                  tool_count: 1,
                }
              );
              // Show tool name as status
              const streamingMsgId = get().streamingMessageId;
              if (conversationId && streamingMsgId) {
                // Format tool name nicely (e.g., search_recipes -> Searching recipes)
                const friendlyName = formatToolName(toolName);
                set((state) => {
                  const messages =
                    state.messagesByConversationId[conversationId] ?? [];
                  const updatedMessages = messages.map((m) =>
                    m.id === streamingMsgId
                      ? { ...m, statusText: friendlyName }
                      : m
                  );
                  return {
                    messagesByConversationId: {
                      ...state.messagesByConversationId,
                      [conversationId]: updatedMessages,
                    },
                  };
                });
              }
            },

            onToolProposed: (proposalId, data) => {
              if (isStreamInactive()) return;
              logger.debug(`Tool proposed: ${proposalId}`, data);
            },

            onToolResult: (data) => {
              if (isStreamInactive()) return;
              logger.debug('Tool result:', data);
              const rawToolName = data.tool_name;
              const toolName =
                typeof rawToolName === 'string' ? rawToolName : undefined;
              const success = data.status === 'success';
              const errorCode = data.error_code;
              emitProductTelemetryEvent(
                'assistant_tool_completed',
                requestTelemetry,
                {
                  success,
                  error_type:
                    !success && typeof errorCode === 'string'
                      ? errorCode
                      : undefined,
                  tool_names: toolName ? [toolName] : undefined,
                  tool_count: toolName ? 1 : undefined,
                }
              );
            },
          },
          conversation?.title || undefined,
          requestTelemetry,
          storeAbortController.signal,
          conversation?.isLocalOnly === true
        );

        if (
          generation === chatSessionGeneration &&
          !streamCompleted &&
          !streamErrored &&
          !streamCancelled
        ) {
          streamErrored = true;
          emitProductTelemetryEvent(
            'assistant_message_failed',
            requestTelemetry,
            {
              success: false,
              streamed: true,
              latency_ms: getTelemetryLatencyMs(streamStartedAt),
              error_type: 'stream_terminated',
              tool_count: startedToolNames.length,
              tool_names: startedToolNames.slice(0, 10),
            }
          );
          finalizeStreamingState({
            errorDetail:
              'The assistant connection closed unexpectedly. Please try again.',
          });
        }
      },

      cancelPendingAssistantReply: () => {
        const conversationId = get().streamingConversationId;
        const streamingMessageId = get().streamingMessageId;
        const abortController = get()._abortController;
        if (abortController) {
          abortController.abort();
        }

        if (conversationId && streamingMessageId) {
          set((state) => {
            const messages =
              state.messagesByConversationId[conversationId] ?? [];
            const updatedMessages = messages.map((m) => {
              if (m.id === streamingMessageId) {
                return { ...m, isStreaming: false, statusText: undefined };
              }
              return m;
            });
            const localAssistant =
              updatedMessages.find((m) => m.id === streamingMessageId) ?? null;
            const localUserIndex = updatedMessages
              .map((message) => message.role)
              .lastIndexOf('user');
            const localUser =
              localUserIndex >= 0 ? updatedMessages[localUserIndex] : null;
            const terminalHistory =
              localAssistant && localUser
                ? [
                    ...(
                      state.terminalHistoryByConversationId[conversationId] ??
                      []
                    ).map((terminal) =>
                      !localAssistant.isLocalOnly &&
                      !terminal.serverUserId &&
                      !terminal.nextServerAssistantId
                        ? {
                            ...terminal,
                            nextServerAssistantId: localAssistant.id,
                          }
                        : terminal
                    ),
                    {
                      user: localUser,
                      assistant: localAssistant,
                      previousMessageId: previousHistoryAnchor(
                        updatedMessages,
                        localUserIndex,
                        state.terminalHistoryByConversationId[conversationId] ??
                          []
                      ),
                      ambiguous: (
                        state.terminalHistoryByConversationId[conversationId] ??
                        []
                      ).some(
                        (terminal) =>
                          terminal.ambiguous &&
                          terminal.user.content === localUser.content &&
                          !terminal.serverUserId
                      ),
                    },
                  ]
                : (state.terminalHistoryByConversationId[conversationId] ?? []);
            return {
              messagesByConversationId: {
                ...state.messagesByConversationId,
                [conversationId]: updatedMessages,
              },
              pendingHistoryByConversationId: {
                ...state.pendingHistoryByConversationId,
                [conversationId]: null,
              },
              terminalHistoryByConversationId:
                localAssistant && localUser
                  ? {
                      ...state.terminalHistoryByConversationId,
                      [conversationId]: terminalHistory.slice(
                        -MAX_TERMINAL_TURNS_PER_CONVERSATION
                      ),
                    }
                  : state.terminalHistoryByConversationId,
            };
          });
        }

        set({
          isStreaming: false,
          streamingMessageId: null,
          streamingConversationId: null,
          _abortController: null,
        });
      },

      clearConversation: (id: string) => {
        set((state) => {
          const {
            [id]: _removedCursor,
            ...oldestServerMessageIdByConversationId
          } = state.oldestServerMessageIdByConversationId;
          return {
            messagesByConversationId: {
              ...state.messagesByConversationId,
              [id]: [],
            },
            oldestServerMessageIdByConversationId,
          };
        });
      },

      acceptAction: async (actionId: string) => {
        try {
          await acceptAction(actionId);
        } catch (err) {
          logger.error('Failed to accept action:', err);
          throw err;
        }
      },

      cancelAction: async (actionId: string) => {
        try {
          await cancelAction(actionId);
        } catch (err) {
          logger.error('Failed to cancel action:', err);
          throw err;
        }
      },

      appendLocalAssistantMessage: (
        text: string,
        conversationIdOverride?: string
      ) => {
        const trimmed = text.trim();
        if (!trimmed) return;

        const conversationId =
          conversationIdOverride ?? get().activeConversationId;
        if (!conversationId) return;

        // Only append if the conversation exists locally.
        // (This prevents creating messages for unknown/expired conversation IDs.)
        const conversationExists = get().conversations.some(
          (conversation) => conversation.id === conversationId
        );
        if (!conversationExists) return;

        const now = getNowIso();
        const message: Message = {
          id: createId(),
          conversationId,
          role: 'assistant',
          blocks: [{ type: 'text', text: trimmed }],
          createdAt: now,
          isLocalOnly: true,
        };

        set((state) => {
          const nextMessages = capMessages([
            ...(state.messagesByConversationId[conversationId] ?? []),
            message,
          ]);

          return {
            messagesByConversationId: {
              ...state.messagesByConversationId,
              [conversationId]: nextMessages,
            },
            conversations: state.conversations.map((c) =>
              c.id === conversationId ? { ...c, lastMessageAt: now } : c
            ),
          };
        });
      },

      clearError: () => {
        set({ error: null });
      },
    }),
    {
      name: 'chat',
      version: CHAT_STORE_VERSION,
      migrate: (persistedState, version) =>
        migratePersistedChatState(persistedState, version) as ChatState,
      merge: (persistedState, currentState) => {
        const persisted = persistedState as PersistedChatState | undefined;
        if (!persisted?.accountId) return currentState;
        return {
          ...currentState,
          ...persisted,
          oldestServerMessageIdByConversationId:
            persisted.oldestServerMessageIdByConversationId ?? {},
        };
      },
      partialize: (state) => ({
        conversations: state.conversations,
        activeConversationId: state.activeConversationId,
        activeGeneralConversationId: state.activeGeneralConversationId,
        activeRecipeConversationIds: state.activeRecipeConversationIds,
        messagesByConversationId: state.messagesByConversationId,
        hasPreviousMessagesByConversationId:
          state.hasPreviousMessagesByConversationId,
        oldestServerMessageIdByConversationId:
          state.oldestServerMessageIdByConversationId,
        pendingHistoryByConversationId: state.pendingHistoryByConversationId,
        terminalHistoryByConversationId: state.terminalHistoryByConversationId,
        accountId: state.accountId,
      }),
      onRehydrateStorage: () => (state) => {
        if (state) {
          const currentAccountId = useAuthStore.getState().user?.id ?? null;
          if (
            state.accountId !== null &&
            currentAccountId !== null &&
            state.accountId !== currentAccountId
          ) {
            state.conversations = [];
            state.activeConversationId = null;
            state.activeGeneralConversationId = null;
            state.activeRecipeConversationIds = {};
            state.confirmedRecipeConversationIds = {};
            state.messagesByConversationId = {};
            state.hasPreviousMessagesByConversationId = {};
            state.oldestServerMessageIdByConversationId = {};
            state.pendingHistoryByConversationId = {};
            state.terminalHistoryByConversationId = {};
          }
          if (currentAccountId !== null) state.accountId = currentAccountId;
          state.hasHydrated =
            currentAccountId !== null || !useAuthStore.getState().token;
        }
      },
    }
  )
);

useAuthStore.subscribe?.((state, previous) => {
  const cachedAccountId = useChatStore.getState().accountId;
  const ownerMismatch =
    Boolean(state.user) &&
    cachedAccountId !== null &&
    state.user?.id !== cachedAccountId;
  const logoutOrAccountChange =
    Boolean(previous.token) &&
    (!state.token ||
      Boolean(
        previous.user && state.user && state.user.id !== previous.user.id
      ));
  if (!logoutOrAccountChange && !ownerMismatch) {
    if (
      state.user &&
      (!cachedAccountId || !useChatStore.getState().hasHydrated)
    ) {
      useChatStore.setState({ accountId: state.user.id, hasHydrated: true });
    } else if (state.token && !state.user) {
      useChatStore.setState({ hasHydrated: false });
    }
    return;
  }

  chatSessionGeneration += 1;
  recipeResumeRequestSequence += 1;
  if (state.logoutReason === 'expired' && cachedAccountId) {
    const chat = useChatStore.getState();
    const pendingMessages =
      chat.messagesByConversationId[chat.streamingConversationId ?? ''] ?? [];
    const pendingUser = [...pendingMessages]
      .reverse()
      .find((message) => message.role === 'user');
    if (pendingUser?.content)
      savePendingChatRecovery(cachedAccountId, pendingUser.content);
  }
  useChatStore.getState().cancelPendingAssistantReply();
  useChatStore.setState({
    conversations: [],
    activeConversationId: null,
    activeGeneralConversationId: null,
    activeRecipeConversationIds: {},
    confirmedRecipeConversationIds: {},
    messagesByConversationId: {},
    hasPreviousMessagesByConversationId: {},
    oldestServerMessageIdByConversationId: {},
    pendingHistoryByConversationId: {},
    terminalHistoryByConversationId: {},
    isLoading: false,
    error: null,
    accountId: state.user?.id ?? null,
    hasHydrated: true,
  });
});
