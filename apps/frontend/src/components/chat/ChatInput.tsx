import { Send, Square } from 'lucide-react';
import {
  useCallback,
  useEffect,
  useState,
  type FormEvent,
  type KeyboardEvent,
} from 'react';

import { useIsMobile } from '../../hooks/useMediaQuery';
import { useChatStore } from '../../stores/useChatStore';
import { useAuthStore } from '../../stores/useAuthStore';
import { takePendingChatRecovery } from '../../utils/sessionRecovery';
import { Button } from '../ui/Button';
import { Textarea } from '../ui/Textarea';

interface ChatInputProps {
  disabled?: boolean;
  conversationId?: string | null;
}

export function ChatInput({
  disabled = false,
  conversationId,
}: ChatInputProps) {
  const [message, setMessage] = useState('');
  const userId = useAuthStore((s) => s.user?.id);
  const isLoading = useChatStore((s) => s.isLoading);
  const isStreaming = useChatStore((s) => s.isStreaming);
  const isActiveStream = useChatStore(
    (s) =>
      s.isStreaming &&
      s.streamingConversationId !== null &&
      s.streamingConversationId ===
        (conversationId ?? s.activeConversationId) &&
      conversationId !== null
  );
  const sendMessage = useChatStore((s) => s.sendMessage);
  const cancelPendingAssistantReply = useChatStore(
    (s) => s.cancelPendingAssistantReply
  );
  const isMobile = useIsMobile();

  useEffect(() => {
    if (!userId) return;
    const recovered = takePendingChatRecovery(userId);
    if (recovered) setMessage((current) => current || recovered);
  }, [userId]);

  const sendCurrentMessage = useCallback(async () => {
    const trimmed = message.trim();
    if (!trimmed || disabled || isLoading || isStreaming) return;

    await sendMessage(trimmed);
    setMessage((current) => (current === message ? '' : current));
  }, [disabled, isLoading, isStreaming, message, sendMessage]);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (isActiveStream) {
      cancelPendingAssistantReply();
      return;
    }
    await sendCurrentMessage();
  };

  const handleKeyDown = async (
    e: KeyboardEvent<HTMLTextAreaElement | HTMLInputElement>
  ) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      await sendCurrentMessage();
      return;
    }

    if (e.key === 'Escape') {
      setMessage('');
    }
  };

  return (
    <form onSubmit={handleSubmit} className="flex items-end gap-2">
      <label className="sr-only" htmlFor="assistant-message">
        Message Nibble
      </label>
      <p id="assistant-message-help" className="sr-only">
        Press Enter to send. Press Shift plus Enter for a new line.
      </p>

      {isMobile ? (
        <input
          id="assistant-message"
          value={message}
          onChange={(e) => setMessage(e.target.value)}
          onKeyDown={handleKeyDown}
          disabled={disabled || isStreaming}
          // Some mobile keyboards only support voice typing reliably in
          // single-line inputs (vs. multiline textareas).
          autoCorrect="on"
          autoCapitalize="sentences"
          spellCheck={true}
          inputMode="text"
          enterKeyHint="send"
          placeholder="Ask Nibble about a recipe, ingredient, or meal idea…"
          aria-label="Message Nibble"
          aria-describedby="assistant-message-help"
          className="h-12 flex-1 rounded-md border border-gray-500 bg-white px-3 py-2 text-base shadow-sm placeholder:text-gray-500 disabled:bg-gray-100"
        />
      ) : (
        <Textarea
          id="assistant-message"
          value={message}
          onChange={(e) => setMessage(e.target.value)}
          onKeyDown={handleKeyDown}
          disabled={disabled || isStreaming}
          rows={2}
          autoCorrect="on"
          autoCapitalize="sentences"
          spellCheck={true}
          inputMode="text"
          enterKeyHint="send"
          placeholder="Ask Nibble about a recipe, ingredient, or meal idea…"
          aria-label="Message Nibble"
          aria-describedby="assistant-message-help"
          className="min-h-12 flex-1 border-gray-500 bg-white shadow-sm placeholder:text-gray-500 disabled:bg-gray-100"
        />
      )}

      {isActiveStream ? (
        <Button
          type="submit"
          variant="secondary"
          className="h-12 w-12 shrink-0 p-0"
          aria-label="Cancel response"
        >
          <Square className="h-5 w-5" aria-hidden="true" />
        </Button>
      ) : (
        <Button
          type="submit"
          variant="primary"
          disabled={disabled || !message.trim() || isLoading || isStreaming}
          className="h-12 w-12 shrink-0 p-0"
          aria-label="Send message"
        >
          <Send className="h-5 w-5" aria-hidden="true" />
        </Button>
      )}
    </form>
  );
}
