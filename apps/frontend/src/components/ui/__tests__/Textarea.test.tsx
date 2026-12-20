import '@testing-library/jest-dom';
import { fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Textarea } from '../Textarea';

describe('Textarea', () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('renders with provided props and forwards native attributes', () => {
    render(<Textarea value="initial" rows={4} placeholder="Enter text" />);

    const el = screen.getByPlaceholderText('Enter text') as HTMLTextAreaElement;
    expect(el).toBeInTheDocument();
    expect(el.value).toBe('initial');
    expect(el.getAttribute('rows')).toBe('4');
  });

  it('applies focus styles by default', () => {
    render(<Textarea value="" placeholder="focus-test" />);
    const el = screen.getByPlaceholderText('focus-test');

    // Default Textarea applies the focus class
    expect(el).toHaveClass('focus:border-blue-500');
  });

  it('does not include focus styles when focus={false}', () => {
    render(<Textarea value="" placeholder="no-focus" focus={false} />);
    const el = screen.getByPlaceholderText('no-focus');

    expect(el).not.toHaveClass('focus:border-blue-500');
    expect(el).not.toHaveClass('focus:ring-2');
  });

  it('forwards onChange and onPaste events', () => {
    const onChange = vi.fn();
    const onPaste = vi.fn();

    render(
      <Textarea
        value=""
        placeholder="events"
        onChange={onChange}
        onPaste={onPaste}
      />
    );

    const el = screen.getByPlaceholderText('events');

    fireEvent.change(el, { target: { value: 'hello' } });
    expect(onChange).toHaveBeenCalled();

    fireEvent.paste(el, {
      clipboardData: { getData: () => 'pasted' },
    } as unknown as Event);
    expect(onPaste).toHaveBeenCalled();
  });

  it('grows and shrinks when the text changes', () => {
    vi.spyOn(Element.prototype, 'scrollHeight', 'get').mockImplementation(
      function (this: Element) {
        return (this as HTMLTextAreaElement).value.length > 10 ? 180 : 80;
      }
    );
    const { rerender } = render(
      <Textarea autoResize value="A long instruction" readOnly />
    );
    const textarea = screen.getByRole('textbox');
    expect(textarea).toHaveStyle({ height: '180px' });

    rerender(<Textarea autoResize value="Short" readOnly />);
    expect(textarea).toHaveStyle({ height: '80px' });
  });

  it('recalculates the height after resizing when ResizeObserver is unavailable', () => {
    vi.stubGlobal('ResizeObserver', undefined);
    const scrollHeight = vi
      .spyOn(Element.prototype, 'scrollHeight', 'get')
      .mockReturnValue(80);
    render(<Textarea autoResize value="Instruction" readOnly />);
    const textarea = screen.getByRole('textbox');
    expect(textarea).toHaveStyle({ height: '80px' });

    scrollHeight.mockReturnValue(140);
    fireEvent(window, new Event('resize'));
    expect(textarea).toHaveStyle({ height: '140px' });
  });

  it('recalculates the height when ResizeObserver reports a width change', () => {
    let resizeCallback:
      | ((entries: Array<{ contentRect: { width: number } }>) => void)
      | undefined;
    const disconnect = vi.fn();

    class MockResizeObserver {
      constructor(
        callback: (entries: Array<{ contentRect: { width: number } }>) => void
      ) {
        resizeCallback = callback;
      }

      observe = vi.fn();
      disconnect = disconnect;
      unobserve = vi.fn();
    }

    vi.stubGlobal('ResizeObserver', MockResizeObserver);
    const scrollHeight = vi
      .spyOn(Element.prototype, 'scrollHeight', 'get')
      .mockReturnValue(80);
    const { unmount } = render(
      <Textarea autoResize value="Instruction" readOnly />
    );
    const textarea = screen.getByRole('textbox');

    scrollHeight.mockReturnValue(140);
    resizeCallback?.([{ contentRect: { width: 320 } }]);
    expect(textarea).toHaveStyle({ height: '140px' });

    unmount();
    expect(disconnect).toHaveBeenCalled();
  });

  it('recalculates the height on input for uncontrolled textareas', () => {
    vi.spyOn(Element.prototype, 'scrollHeight', 'get').mockImplementation(
      function (this: Element) {
        return (this as HTMLTextAreaElement).value.length > 10 ? 180 : 80;
      }
    );
    render(<Textarea autoResize defaultValue="" />);
    const textarea = screen.getByRole('textbox');

    fireEvent.input(textarea, {
      target: { value: 'A much longer instruction' },
    });

    expect(textarea).toHaveStyle({ height: '180px' });
  });
});
