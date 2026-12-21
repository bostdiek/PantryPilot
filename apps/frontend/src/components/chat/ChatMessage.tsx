import { useMemo } from 'react';

import type { ChatContentBlock, UserFeedback } from '../../types/Chat';

import {
  ActionBlock,
  LinkBlock,
  MealProposalBlock,
  RecipeCardBlock,
  TextBlock,
  UnknownBlock,
} from './blocks';
import { FeedbackButtons } from './FeedbackButtons';

/** Message type that supports both legacy content and new blocks format */
export interface ChatMessageData {
  id: string;
  conversationId: string;
  role: 'user' | 'assistant';
  /** Plain text content (user messages, or legacy assistant messages) */
  content?: string;
  /** Structured content blocks (assistant messages) */
  blocks?: ChatContentBlock[];
  createdAt: string;
  /** Whether the message is still being streamed */
  isStreaming?: boolean;
  /** Current status text to show during streaming (e.g., "Searching recipes...") */
  statusText?: string;
  streamError?: string;
  /** User feedback on assistant response for training data quality */
  userFeedback?: UserFeedback;
}

interface ChatMessageProps {
  message: ChatMessageData;
  /** Callback when an action is accepted */
  onAcceptAction?: (actionId: string) => Promise<void>;
  /** Callback when an action is canceled */
  onCancelAction?: (actionId: string) => Promise<void>;
  /** Callback when user submits feedback on an assistant message */
  onFeedbackSubmitted?: (
    messageId: string,
    feedback: 'positive' | 'negative'
  ) => void;
}

/**
 * Renders a single block based on its type.
 */
function renderBlock(
  block: ChatContentBlock,
  index: number,
  onAcceptAction?: (actionId: string) => Promise<void>,
  onCancelAction?: (actionId: string) => Promise<void>
) {
  const key = `block-${index}`;

  switch (block.type) {
    case 'text':
      return <TextBlock key={key} block={block} />;
    case 'link':
      return <LinkBlock key={key} block={block} />;
    case 'recipe_card':
      return <RecipeCardBlock key={key} block={block} />;
    case 'action':
      return (
        <ActionBlock
          key={key}
          block={block}
          onAccept={onAcceptAction}
          onCancel={onCancelAction}
        />
      );
    case 'meal_proposal':
      return <MealProposalBlock key={key} block={block} />;
    default:
      return <UnknownBlock key={key} block={block} />;
  }
}

export function ChatMessage({
  message,
  onAcceptAction,
  onCancelAction,
  onFeedbackSubmitted,
}: ChatMessageProps) {
  const isUser = message.role === 'user';
  const isAssistant = message.role === 'assistant';
  const showFeedback = isAssistant && !message.isStreaming;

  const formattedTime = useMemo(() => {
    return new Intl.DateTimeFormat(undefined, {
      hour: 'numeric',
      minute: '2-digit',
    }).format(new Date(message.createdAt));
  }, [message.createdAt]);

  const speaker = isUser ? 'You' : 'Nibble';

  // Determine content to render
  const renderContent = () => {
    // User messages always render as plain text
    if (isUser) {
      return (
        <div className="text-base leading-relaxed whitespace-pre-wrap">
          {message.content}
        </div>
      );
    }

    // Streaming indicator component
    const StreamingIndicator = () => (
      <div className="flex items-center gap-2 text-gray-500">
        <span className="inline-block h-2 w-2 animate-pulse rounded-full bg-gray-400" />
        <span className="text-xs italic">
          {message.statusText || 'Nibble is typing...'}
        </span>
      </div>
    );

    // Assistant messages: prefer blocks, fall back to content
    if (message.blocks && message.blocks.length > 0) {
      return (
        <div className="space-y-1">
          {message.blocks.map((block, index) =>
            renderBlock(block, index, onAcceptAction, onCancelAction)
          )}
          {message.isStreaming && <StreamingIndicator />}
        </div>
      );
    }

    // Legacy assistant message with plain content
    if (message.content) {
      return (
        <div className="text-base leading-relaxed whitespace-pre-wrap">
          {message.content}
          {message.isStreaming && (
            <span className="ml-1 inline-block h-2 w-2 animate-pulse rounded-full bg-gray-400" />
          )}
        </div>
      );
    }

    // Streaming message with no content yet
    if (message.isStreaming) {
      return <StreamingIndicator />;
    }

    return null;
  };

  return (
    <li className={isUser ? 'flex justify-end' : 'flex justify-start'}>
      <article role="article" aria-label={`${speaker} message`}>
        <div
          className={
            isUser
              ? 'bg-primary-600 max-w-[75%] rounded-lg p-3 text-white md:max-w-[80%]'
              : 'max-w-[75%] rounded-lg bg-gray-100 p-3 text-gray-900 md:max-w-[80%]'
          }
        >
          {renderContent()}
          {message.streamError && (
            <p role="alert" className="mt-2 text-sm text-red-700">
              {message.streamError}
            </p>
          )}
          <div
            className={
              isUser
                ? 'text-primary-100 mt-1 flex items-center justify-end text-xs'
                : 'mt-1 flex items-center justify-between text-xs text-gray-500'
            }
          >
            <span>
              <span className="sr-only">{speaker} at </span>
              {formattedTime}
            </span>
            {showFeedback && (
              <FeedbackButtons
                messageId={message.id}
                initialFeedback={message.userFeedback}
                onFeedbackSubmitted={onFeedbackSubmitted}
              />
            )}
          </div>
        </div>
      </article>
    </li>
  );
}
