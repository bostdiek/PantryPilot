import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { AddByPhotoModal } from '../AddByPhotoModal';

// Mock navigation
const mockNavigate = vi.fn();
vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual('react-router-dom');
  return { ...actual, useNavigate: () => mockNavigate };
});

// Basic mocks for stores and utilities used by the component
let isAuthenticated = true;
vi.mock('../../../stores/useAuthStore', () => ({
  useIsAuthenticated: () => isAuthenticated,
  useAuthStore: { getState: () => ({ token: isAuthenticated ? 'tok' : null }) },
}));
vi.mock('../../../stores/useRecipeStore', () => ({
  useRecipeStore: { getState: () => ({ setFormFromSuggestion: vi.fn() }) },
}));
const mockUseIsMobile = vi.fn(() => false);
vi.mock('../../../hooks/useMediaQuery', () => ({
  useIsMobile: () => mockUseIsMobile(),
}));
vi.mock('../../../lib/logger', () => ({
  logger: { debug: vi.fn(), warn: vi.fn(), error: vi.fn() },
}));
vi.mock('../../../lib/telemetry', () => ({
  createProductTelemetryRequestMetadata: vi.fn(() => ({
    requestId: 'test-req-id',
    featureName: 'image_import',
  })),
  emitProductTelemetryEvent: vi.fn(),
  getTelemetryLatencyMs: vi.fn(() => 42),
  classifyTelemetryError: vi.fn(() => 'mock_error'),
}));
vi.mock('../../../utils/generateImageThumbnail', () => ({
  generateImageThumbnail: vi.fn().mockResolvedValue(null),
}));

const mockExtractStream = vi.fn();
vi.mock('../../../api/endpoints/aiDrafts', () => ({
  extractRecipeFromImageStream: (...args: any[]) => mockExtractStream(...args),
  extractRecipeFromImage: () =>
    Promise.resolve({ signed_url: '/recipes/new?ai=1&draftId=fallback' }),
  isSafeInternalPath: (u: string) => {
    try {
      const a = new URL(u, window.location.origin);
      return (
        a.origin === window.location.origin && a.pathname.startsWith('/recipes')
      );
    } catch {
      return false;
    }
  },
}));

describe('AddByPhotoModal (focused)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    document.body.innerHTML = '';
    // ensure default authenticated state for each test
    isAuthenticated = true;
    mockUseIsMobile.mockReturnValue(false);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('keeps camera and browse controls available and extracts all selected photos on mobile', async () => {
    mockUseIsMobile.mockReturnValue(true);
    mockExtractStream.mockResolvedValue(new AbortController());
    const user = userEvent.setup();
    render(<AddByPhotoModal isOpen={true} onClose={vi.fn()} />);

    const cameraInput = document.querySelector(
      'input[capture="environment"]'
    ) as HTMLInputElement;
    const fileInput = screen.getByLabelText('Choose files');
    const cameraClick = vi.spyOn(cameraInput, 'click');
    const fileClick = vi.spyOn(fileInput, 'click');
    const first = new File(['first'], 'page1.jpg', { type: 'image/jpeg' });
    const second = new File(['second'], 'page2.jpg', { type: 'image/jpeg' });
    const third = new File(['third'], 'page3.jpg', { type: 'image/jpeg' });

    await user.click(screen.getByRole('button', { name: /take photo/i }));
    expect(cameraClick).toHaveBeenCalledTimes(1);
    await user.upload(cameraInput, first);
    expect(screen.getByText('1. page1.jpg')).toBeInTheDocument();

    cameraClick.mockClear();
    await user.click(screen.getByRole('button', { name: /take photo/i }));
    expect(cameraClick).toHaveBeenCalledTimes(1);
    await user.upload(cameraInput, second);

    await user.click(
      screen.getByRole('button', { name: /open file chooser/i })
    );
    expect(fileClick).toHaveBeenCalledTimes(1);
    await user.upload(fileInput, third);

    expect(screen.getByText('1. page1.jpg')).toBeInTheDocument();
    expect(screen.getByText('2. page2.jpg')).toBeInTheDocument();
    expect(screen.getByText('3. page3.jpg')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /extract recipe/i }));
    expect(mockExtractStream).toHaveBeenCalledWith(
      [first, second, third],
      expect.any(Function),
      expect.any(Function),
      expect.any(Function),
      expect.any(Object)
    );
    expect(screen.getByRole('button', { name: /take photo/i })).toBeDisabled();
    expect(
      screen.getByRole('button', { name: /open file chooser/i })
    ).toBeDisabled();
  });

  it('shows validation error for non-image files', async () => {
    const onClose = vi.fn();
    render(<AddByPhotoModal isOpen={true} onClose={onClose} />);

    const input = document.querySelector(
      'input[type=file]'
    ) as HTMLInputElement;
    const bad = new File(['x'], 'bad.txt', { type: 'text/plain' });
    fireEvent.change(input, { target: { files: [bad] } });

    await waitFor(() =>
      expect(screen.getByText(/Please select only image files/)).toBeTruthy()
    );
  });

  it('redirects to login when not authenticated', async () => {
    // simulate unauthenticated by toggling the mocked value
    // the module mock above reads `isAuthenticated` variable, so set it false
    // instead of trying to re-require the module which fails in this env
    // (avoid runtime require in tests)
    isAuthenticated = false;
    const onClose = vi.fn();
    render(<AddByPhotoModal isOpen={true} onClose={onClose} />);

    const input = document.querySelector(
      'input[type=file]'
    ) as HTMLInputElement;
    const img = new File(['i'], 'i.jpg', { type: 'image/jpeg' });
    fireEvent.change(input, { target: { files: [img] } });

    const btn = screen.getByText('Extract Recipe');
    await userEvent.click(btn);

    await waitFor(() => expect(mockNavigate).toHaveBeenCalled());
  });

  it('navigates to signed_url when stream completes with a safe URL', async () => {
    const onClose = vi.fn();
    mockExtractStream.mockImplementation(
      async (_files: File[], _onProgress: any, onComplete: any) => {
        // simulate server returning safe signed_url
        onComplete('/recipes/new?ai=1&draftId=abc', 'abc');
        return new AbortController();
      }
    );

    render(<AddByPhotoModal isOpen={true} onClose={onClose} />);

    const input = document.querySelector(
      'input[type=file]'
    ) as HTMLInputElement;
    const img = new File(['i'], 'i.jpg', { type: 'image/jpeg' });
    fireEvent.change(input, { target: { files: [img] } });

    const btn = screen.getByText('Extract Recipe');
    await userEvent.click(btn);

    await waitFor(() => {
      expect(mockExtractStream).toHaveBeenCalledWith(
        expect.any(Array),
        expect.any(Function),
        expect.any(Function),
        expect.any(Function),
        expect.objectContaining({
          featureName: 'image_import',
        })
      );
      expect(mockNavigate).toHaveBeenCalledWith(
        '/recipes/new?ai=1&draftId=abc'
      );
      expect(onClose).toHaveBeenCalled();
    });
  });
});
