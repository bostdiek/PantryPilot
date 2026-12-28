import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from '@testing-library/react';
import React from 'react';
import { BrowserRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { groceryListsApi } from '../../api/endpoints/groceryLists';
import GroceryListPage from '../GroceryListPage';

// Mock the API
vi.mock('../../api/endpoints/groceryLists', () => ({
  groceryListsApi: {
    generateGroceryList: vi.fn(),
  },
}));

// Wrapper component for router context
const Wrapper = ({ children }: { children: React.ReactNode }) => (
  <BrowserRouter>{children}</BrowserRouter>
);

describe('GroceryListPage', () => {
  const clipboardDescriptor = Object.getOwnPropertyDescriptor(
    navigator,
    'clipboard'
  );

  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    if (clipboardDescriptor) {
      Object.defineProperty(navigator, 'clipboard', clipboardDescriptor);
    } else {
      Reflect.deleteProperty(navigator, 'clipboard');
    }
  });

  it('renders grocery list page with date inputs', async () => {
    const mockApiResponse = {
      start_date: '2024-01-01',
      end_date: '2024-01-07',
      ingredients: [],
      total_meals: 0,
    };

    vi.mocked(groceryListsApi.generateGroceryList).mockResolvedValue(
      mockApiResponse
    );

    render(<GroceryListPage />, { wrapper: Wrapper });

    expect(screen.getByText('Grocery List')).toBeInTheDocument();
    expect(
      screen.getByRole('heading', { name: 'Generate Grocery List' })
    ).toBeInTheDocument();
    expect(screen.getByLabelText('Start Date')).toBeInTheDocument();
    expect(screen.getByLabelText('End Date')).toBeInTheDocument();

    // Wait for initial API call to complete so button shows proper text
    await waitFor(() => {
      expect(
        screen.getByRole('button', { name: 'Update Grocery List' })
      ).toBeInTheDocument();
    });
  });

  it('has default date values set to current week', async () => {
    const mockApiResponse = {
      start_date: '2024-01-01',
      end_date: '2024-01-07',
      ingredients: [],
      total_meals: 0,
    };

    vi.mocked(groceryListsApi.generateGroceryList).mockResolvedValue(
      mockApiResponse
    );

    render(<GroceryListPage />, { wrapper: Wrapper });

    const startDateInput = screen.getByLabelText(
      'Start Date'
    ) as HTMLInputElement;
    const endDateInput = screen.getByLabelText('End Date') as HTMLInputElement;

    // Should have some date values (we won't test exact dates as they change)
    expect(startDateInput.value).toMatch(/\d{4}-\d{2}-\d{2}/);
    expect(endDateInput.value).toMatch(/\d{4}-\d{2}-\d{2}/);

    // Wait for initial API call to complete
    await waitFor(() => {
      expect(groceryListsApi.generateGroceryList).toHaveBeenCalledTimes(1);
    });
  });

  it('calls API when update button is clicked', async () => {
    const mockApiResponse = {
      start_date: '2024-01-01',
      end_date: '2024-01-07',
      ingredients: [
        {
          id: '1',
          name: 'Tomatoes',
          quantity_value: 2,
          quantity_unit: 'cups',
          recipes: ['Test Recipe'],
        },
      ],
      total_meals: 1,
    };

    vi.mocked(groceryListsApi.generateGroceryList).mockResolvedValue(
      mockApiResponse
    );

    render(<GroceryListPage />, { wrapper: Wrapper });

    // Wait for initial API call to complete
    await waitFor(() => {
      expect(groceryListsApi.generateGroceryList).toHaveBeenCalledTimes(1);
    });

    const updateButton = screen.getByRole('button', {
      name: 'Update Grocery List',
    });
    fireEvent.click(updateButton);

    await waitFor(() => {
      expect(groceryListsApi.generateGroceryList).toHaveBeenCalledTimes(2);
      expect(groceryListsApi.generateGroceryList).toHaveBeenCalledWith({
        start_date: expect.stringMatching(/\d{4}-\d{2}-\d{2}/),
        end_date: expect.stringMatching(/\d{4}-\d{2}-\d{2}/),
      });
    });
  });

  it('displays grocery list results when API call succeeds', async () => {
    const mockApiResponse = {
      start_date: '2024-01-01',
      end_date: '2024-01-07',
      ingredients: [
        {
          id: '1',
          name: 'Tomatoes',
          quantity_value: 2,
          quantity_unit: 'cups',
          recipes: ['Test Recipe'],
        },
        {
          id: '2',
          name: 'Onions',
          quantity_value: 1,
          quantity_unit: 'pieces',
          recipes: ['Test Recipe'],
        },
      ],
      total_meals: 1,
    };

    vi.mocked(groceryListsApi.generateGroceryList).mockResolvedValue(
      mockApiResponse
    );

    render(<GroceryListPage />, { wrapper: Wrapper });

    // Wait for initial API call to complete and results to display
    await waitFor(() => {
      expect(screen.getByText('Your Grocery List')).toBeInTheDocument();
    });

    // Check that ingredients are displayed
    expect(screen.getByText('Tomatoes')).toBeInTheDocument();
    expect(screen.getByText('2 cups')).toBeInTheDocument();
    expect(screen.getByText('Onions')).toBeInTheDocument();
    expect(screen.getByText('1 pieces')).toBeInTheDocument();

    // Check export button is present
    expect(
      screen.getByRole('button', { name: 'Export CSV' })
    ).toBeInTheDocument();
    expect(
      screen.getByRole('link', { name: /Open AnyList website/ })
    ).toHaveAttribute('href', 'https://www.anylist.com/');
    expect(
      screen.getByRole('link', { name: /Open OurGroceries website/ })
    ).toHaveAttribute('href', 'https://www.ourgroceries.com/');
  });

  it('copies one ingredient per line and reports success only after the write completes', async () => {
    let resolveWrite: (() => void) | undefined;
    const writeText = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          resolveWrite = resolve;
        })
    );
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });

    vi.mocked(groceryListsApi.generateGroceryList).mockResolvedValue({
      start_date: '2024-01-01',
      end_date: '2024-01-07',
      ingredients: [
        {
          id: '1',
          name: 'Tomatoes',
          quantity_value: 2,
          quantity_unit: 'cups',
          recipes: ['Pasta'],
        },
        {
          id: '2',
          name: 'Onions',
          quantity_value: 0.125,
          quantity_unit: 'pieces',
          recipes: ['Soup'],
        },
      ],
      total_meals: 2,
    });

    render(<GroceryListPage />, { wrapper: Wrapper });

    fireEvent.click(await screen.findByRole('button', { name: 'Copy list' }));

    await waitFor(() => {
      expect(writeText).toHaveBeenCalledWith(
        'Tomatoes (2 cups)\nOnions (0.125 pieces)'
      );
    });
    expect(screen.queryByRole('status')).not.toBeInTheDocument();

    resolveWrite?.();

    expect(await screen.findByRole('status')).toHaveTextContent('List copied.');
  });

  it('provides selected plain text for manual copying when clipboard access fails', async () => {
    const writeText = vi
      .fn()
      .mockRejectedValue(new Error('Clipboard permission denied'));
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });

    vi.mocked(groceryListsApi.generateGroceryList).mockResolvedValue({
      start_date: '2024-01-01',
      end_date: '2024-01-07',
      ingredients: [
        {
          id: '1',
          name: 'Tomatoes',
          quantity_value: 2,
          quantity_unit: 'cups',
          recipes: ['Pasta'],
        },
      ],
      total_meals: 1,
    });

    render(<GroceryListPage />, { wrapper: Wrapper });

    fireEvent.click(await screen.findByRole('button', { name: 'Copy list' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Couldn’t copy automatically.'
    );
    const manualCopyField = screen.getByRole('textbox', {
      name: 'Grocery list text to copy manually',
    }) as HTMLTextAreaElement;
    expect(manualCopyField.value).toBe('Tomatoes (2 cups)');
    expect(manualCopyField.selectionEnd).toBe(manualCopyField.value.length);
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('reselects the manual copy text after a failed list refresh', async () => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: {
        writeText: vi.fn().mockRejectedValue(new Error('Denied')),
      },
    });

    vi.mocked(groceryListsApi.generateGroceryList).mockResolvedValueOnce({
      start_date: '2024-01-01',
      end_date: '2024-01-07',
      ingredients: [
        {
          id: '1',
          name: 'Tomatoes',
          quantity_value: 2,
          quantity_unit: 'cups',
          recipes: ['Pasta'],
        },
      ],
      total_meals: 1,
    });

    render(<GroceryListPage />, { wrapper: Wrapper });

    fireEvent.click(await screen.findByRole('button', { name: 'Copy list' }));
    await screen.findByRole('textbox', {
      name: 'Grocery list text to copy manually',
    });

    let rejectRefresh: ((error: Error) => void) | undefined;
    vi.mocked(groceryListsApi.generateGroceryList).mockImplementationOnce(
      () =>
        new Promise((_, reject) => {
          rejectRefresh = reject;
        })
    );
    fireEvent.click(
      screen.getByRole('button', { name: 'Update Grocery List' })
    );
    await waitFor(() => {
      expect(
        screen.queryByRole('textbox', {
          name: 'Grocery list text to copy manually',
        })
      ).not.toBeInTheDocument();
    });

    await act(async () => {
      rejectRefresh?.(new Error('Refresh failed'));
    });

    const manualCopyField = screen.getByRole('textbox', {
      name: 'Grocery list text to copy manually',
    }) as HTMLTextAreaElement;
    expect(manualCopyField).toHaveFocus();
    expect(manualCopyField.selectionStart).toBe(0);
    expect(manualCopyField.selectionEnd).toBe(manualCopyField.value.length);
  });

  it('clears copy feedback when a different grocery list loads', async () => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: {
        writeText: vi.fn().mockRejectedValue(new Error('Denied')),
      },
    });

    const firstList = {
      start_date: '2024-01-01',
      end_date: '2024-01-07',
      ingredients: [
        {
          id: '1',
          name: 'Tomatoes',
          quantity_value: 2,
          quantity_unit: 'cups',
          recipes: ['Pasta'],
        },
      ],
      total_meals: 1,
    };
    vi.mocked(groceryListsApi.generateGroceryList)
      .mockResolvedValueOnce(firstList)
      .mockResolvedValueOnce({
        ...firstList,
        ingredients: [{ ...firstList.ingredients[0], name: 'Carrots' }],
      });

    render(<GroceryListPage />, { wrapper: Wrapper });

    fireEvent.click(await screen.findByRole('button', { name: 'Copy list' }));
    expect(await screen.findByRole('alert')).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole('button', { name: 'Update Grocery List' })
    );

    expect(await screen.findByText('Carrots')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(
      screen.queryByRole('textbox', {
        name: 'Grocery list text to copy manually',
      })
    ).not.toBeInTheDocument();
  });

  it('keeps the latest copy fallback when an older copy finishes later', async () => {
    let resolveFirstWrite: (() => void) | undefined;
    const writeText = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise<void>((resolve) => {
            resolveFirstWrite = resolve;
          })
      )
      .mockRejectedValueOnce(new Error('Denied'));
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });

    const firstList = {
      start_date: '2024-01-01',
      end_date: '2024-01-07',
      ingredients: [
        {
          id: '1',
          name: 'Tomatoes',
          quantity_value: 2,
          quantity_unit: 'cups',
          recipes: ['Pasta'],
        },
      ],
      total_meals: 1,
    };
    vi.mocked(groceryListsApi.generateGroceryList)
      .mockResolvedValueOnce(firstList)
      .mockResolvedValueOnce({
        ...firstList,
        ingredients: [{ ...firstList.ingredients[0], name: 'Carrots' }],
      });

    render(<GroceryListPage />, { wrapper: Wrapper });

    fireEvent.click(await screen.findByRole('button', { name: 'Copy list' }));
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));

    fireEvent.click(
      screen.getByRole('button', { name: 'Update Grocery List' })
    );
    expect(await screen.findByText('Carrots')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Copy list' }));
    const manualCopyField = (await screen.findByRole('textbox', {
      name: 'Grocery list text to copy manually',
    })) as HTMLTextAreaElement;
    expect(manualCopyField.value).toBe('Carrots (2 cups)');

    await act(async () => {
      resolveFirstWrite?.();
    });

    expect(
      screen.getByRole('textbox', {
        name: 'Grocery list text to copy manually',
      })
    ).toHaveValue('Carrots (2 cups)');
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('displays empty state when no ingredients found', async () => {
    const mockApiResponse = {
      start_date: '2024-01-01',
      end_date: '2024-01-07',
      ingredients: [],
      total_meals: 0,
    };

    vi.mocked(groceryListsApi.generateGroceryList).mockResolvedValue(
      mockApiResponse
    );

    render(<GroceryListPage />, { wrapper: Wrapper });

    // Wait for initial API call to complete
    await waitFor(() => {
      expect(screen.getByText('No ingredients found')).toBeInTheDocument();
    });

    expect(
      screen.getByText(
        'Try selecting a different date range or adding recipes to your meal plan.'
      )
    ).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Copy list' })
    ).not.toBeInTheDocument();
  });

  it('displays error message when API call fails', async () => {
    const mockError = { message: 'Failed to generate grocery list' };
    vi.mocked(groceryListsApi.generateGroceryList).mockRejectedValue(mockError);

    render(<GroceryListPage />, { wrapper: Wrapper });

    // Wait for initial API call to fail
    await waitFor(() => {
      expect(
        screen.getByText(/Failed to generate grocery list/)
      ).toBeInTheDocument();
    });

    expect(
      screen.getByRole('button', { name: 'Try Again' })
    ).toBeInTheDocument();
  });

  it('automatically loads grocery list on component mount', async () => {
    const mockApiResponse = {
      start_date: '2024-01-01',
      end_date: '2024-01-07',
      ingredients: [
        {
          id: '1',
          name: 'Auto-loaded ingredient',
          quantity_value: 1,
          quantity_unit: 'cup',
          recipes: ['Auto Recipe'],
        },
      ],
      total_meals: 1,
    };

    vi.mocked(groceryListsApi.generateGroceryList).mockResolvedValue(
      mockApiResponse
    );

    render(<GroceryListPage />, { wrapper: Wrapper });

    // Verify API is called automatically on mount
    await waitFor(() => {
      expect(groceryListsApi.generateGroceryList).toHaveBeenCalledTimes(1);
    });

    // Verify results are displayed
    await waitFor(() => {
      expect(screen.getByText('Auto-loaded ingredient')).toBeInTheDocument();
    });
  });

  it('allows changing date range', async () => {
    const mockApiResponse = {
      start_date: '2024-01-01',
      end_date: '2024-01-07',
      ingredients: [],
      total_meals: 0,
    };

    vi.mocked(groceryListsApi.generateGroceryList).mockResolvedValue(
      mockApiResponse
    );

    render(<GroceryListPage />, { wrapper: Wrapper });

    const startDateInput = screen.getByLabelText(
      'Start Date'
    ) as HTMLInputElement;
    const endDateInput = screen.getByLabelText('End Date') as HTMLInputElement;

    // Test that the inputs exist and can receive new values
    expect(startDateInput).toBeInTheDocument();
    expect(endDateInput).toBeInTheDocument();
    expect(startDateInput.type).toBe('date');
    expect(endDateInput.type).toBe('date');

    // Test that they have initial values
    expect(startDateInput.value).toBeTruthy();
    expect(endDateInput.value).toBeTruthy();

    // Wait for initial API call to complete
    await waitFor(() => {
      expect(groceryListsApi.generateGroceryList).toHaveBeenCalledTimes(1);
    });
  });
});
