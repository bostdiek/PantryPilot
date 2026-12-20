import clsx from 'clsx';
import React, { useLayoutEffect, useRef } from 'react';

export interface TextareaProps extends React.TextareaHTMLAttributes<HTMLTextAreaElement> {
  /** When true (default), apply focus styles */
  focus?: boolean;
  /** Grow and shrink to fit the content. */
  autoResize?: boolean;
}

function resizeToContent(element: HTMLTextAreaElement) {
  element.style.height = 'auto';
  const borderHeight = element.offsetHeight - element.clientHeight;
  element.style.height = `${element.scrollHeight + borderHeight}px`;
}

/**
 * Reusable textarea with consistent styling across the app.
 * Accepts all native textarea props and an optional `focus` boolean
 * to toggle focus ring styles (useful for modal previews where focus
 * ring might be undesirable).
 */
export function Textarea({
  focus = true,
  autoResize = false,
  className = '',
  value,
  rows,
  onInput,
  ...props
}: TextareaProps) {
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const base =
    'w-full rounded-md border-gray-300 px-3 py-2 text-base leading-relaxed whitespace-normal';
  const focusClass = 'focus:border-blue-500 focus:ring-2 focus:ring-blue-500';

  useLayoutEffect(() => {
    if (autoResize && textareaRef.current) {
      resizeToContent(textareaRef.current);
    }
  }, [autoResize, value, rows]);

  useLayoutEffect(() => {
    const element = textareaRef.current;
    if (!autoResize || !element) return;

    if (typeof ResizeObserver === 'undefined') {
      const handleResize = () => resizeToContent(element);
      window.addEventListener('resize', handleResize);
      return () => window.removeEventListener('resize', handleResize);
    }

    let width = element.getBoundingClientRect().width;
    const observer = new ResizeObserver((entries) => {
      const nextWidth = entries[0]?.contentRect.width;
      if (nextWidth !== undefined && nextWidth !== width) {
        width = nextWidth;
        resizeToContent(element);
      }
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, [autoResize]);

  return (
    <textarea
      {...props}
      ref={textareaRef}
      value={value}
      rows={rows}
      onInput={(event) => {
        onInput?.(event);
        if (autoResize) resizeToContent(event.currentTarget);
      }}
      className={clsx(
        base,
        autoResize ? 'resize-none overflow-hidden' : 'resize-vertical',
        focus && focusClass,
        className
      )}
    />
  );
}
