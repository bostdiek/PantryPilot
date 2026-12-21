import { useEffect, useRef, useState } from 'react';
import {
  groceryListsApi,
  type GroceryListIngredient,
  type GroceryListRequest,
  type GroceryListResponse,
} from '../api/endpoints/groceryLists';
import { Stack } from '../components/layout';
import { Button, Card, Container, LoadingSpinner } from '../components/ui';
import { useApi } from '../hooks/useApi';

/**
 * Generates CSV content from grocery list ingredients
 */
function generateCSV(ingredients: GroceryListIngredient[]): string {
  const headers = ['Ingredient', 'Quantity', 'Unit', 'Recipes'];
  const rows = ingredients.map((ingredient) => [
    ingredient.name,
    ingredient.quantity_value.toString(),
    ingredient.quantity_unit,
    ingredient.recipes.join('; '),
  ]);

  const csvContent = [headers, ...rows]
    .map((row) =>
      row.map((field) => {
        // Escape quotes and wrap in quotes if field contains comma, quote, or newline
        if (
          field.includes(',') ||
          field.includes('"') ||
          field.includes('\n')
        ) {
          return `"${field.replace(/"/g, '""')}"`;
        }
        return field;
      })
    )
    .map((row) => row.join(','))
    .join('\n');

  return csvContent;
}

/**
 * Downloads CSV content as a file
 */
function downloadCSV(csvContent: string, filename: string): void {
  const blob = new Blob([csvContent], { type: 'text/csv;charset=utf-8;' });
  const link = document.createElement('a');
  const url = URL.createObjectURL(blob);

  link.setAttribute('href', url);
  link.setAttribute('download', filename);
  link.style.visibility = 'hidden';

  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);

  URL.revokeObjectURL(url);
}

function formatQuantity(value: number): string {
  return value % 1 === 0
    ? value.toString()
    : value.toFixed(2).replace(/\.?0+$/, '');
}

function formatCopiedQuantity(value: number): string {
  return value.toLocaleString('en-US', {
    maximumFractionDigits: 6,
    useGrouping: false,
  });
}

function formatPlainTextList(ingredients: GroceryListIngredient[]): string {
  return ingredients
    .map((ingredient) => {
      const name = ingredient.name.replace(/[\r\n]+/g, ' ').trim();
      const unit = ingredient.quantity_unit.replace(/[\r\n]+/g, ' ').trim();
      const quantityAndUnit = [
        formatCopiedQuantity(ingredient.quantity_value),
        unit,
      ]
        .filter(Boolean)
        .join(' ');

      return name
        ? `${name}${quantityAndUnit ? ` (${quantityAndUnit})` : ''}`
        : quantityAndUnit;
    })
    .filter(Boolean)
    .join('\n');
}

type CopyResult = {
  list: GroceryListResponse;
  status: 'copied' | 'failed';
  text: string;
};

/**
 * Gets the current week's start and end dates (Sunday to Saturday)
 */
function getCurrentWeekDates(): { startDate: string; endDate: string } {
  const today = new Date();
  const dayOfWeek = today.getDay(); // 0 = Sunday, 1 = Monday, etc.

  // Calculate Sunday of current week
  const startDate = new Date(today);
  startDate.setDate(today.getDate() - dayOfWeek);

  // Calculate Saturday of current week
  const endDate = new Date(startDate);
  endDate.setDate(startDate.getDate() + 6);

  return {
    startDate: startDate.toISOString().split('T')[0],
    endDate: endDate.toISOString().split('T')[0],
  };
}

function GroceryListPage() {
  const { startDate: defaultStartDate, endDate: defaultEndDate } =
    getCurrentWeekDates();

  const [startDate, setStartDate] = useState(defaultStartDate);
  const [endDate, setEndDate] = useState(defaultEndDate);
  const [copyResult, setCopyResult] = useState<CopyResult | null>(null);
  const [copyingList, setCopyingList] = useState<GroceryListResponse | null>(
    null
  );
  const manualCopyRef = useRef<HTMLTextAreaElement>(null);
  const latestCopyRequestRef = useRef(0);

  const {
    data: groceryList,
    loading,
    error,
    execute: generateGroceryList,
  } = useApi(groceryListsApi.generateGroceryList);
  const currentCopyResult =
    copyResult?.list === groceryList ? copyResult : null;
  const isCopyingCurrentList = copyingList === groceryList;

  // Auto-load grocery list when the selected date range changes.
  // include generateGroceryList in deps to satisfy exhaustive-deps
  useEffect(() => {
    // Avoid running on mount if dates are invalid
    if (!startDate || !endDate) return;

    const request: GroceryListRequest = {
      start_date: startDate,
      end_date: endDate,
    };

    // Fire-and-forget; ensure we swallow unhandled rejections to avoid
    // test runner warnings. The hook still surfaces errors via `error`.
    void generateGroceryList(request).catch(() => {
      // intentionally noop - hook exposes error via `error` for the UI
    });
  }, [startDate, endDate, generateGroceryList]);

  const handleGenerateList = async () => {
    const request: GroceryListRequest = {
      start_date: startDate,
      end_date: endDate,
    };

    // Delegate error handling to the hook which exposes `error` for the UI,
    // but catch here to avoid unhandled rejections in tests/runtime.
    try {
      await generateGroceryList(request);
    } catch {
      // No-op: errors are reflected through the hook's `error` state and
      // shown to users. Swallow here to avoid test runner unhandled rejection.
    }
  };

  const handleExportCSV = () => {
    if (!groceryList?.ingredients) {
      return;
    }

    const csvContent = generateCSV(groceryList.ingredients);
    const filename = `grocery-list-${startDate}-to-${endDate}.csv`;
    downloadCSV(csvContent, filename);
  };

  const handleCopyList = async () => {
    const listToCopy = groceryList;
    if (!listToCopy?.ingredients.length) {
      return;
    }

    const listText = formatPlainTextList(listToCopy.ingredients);
    const copyRequestId = latestCopyRequestRef.current + 1;
    latestCopyRequestRef.current = copyRequestId;
    const isLatestCopyRequest = () =>
      latestCopyRequestRef.current === copyRequestId;

    setCopyResult(null);
    setCopyingList(listToCopy);

    try {
      if (!navigator.clipboard?.writeText) {
        throw new Error('Clipboard access is unavailable');
      }

      await navigator.clipboard.writeText(listText);
      if (isLatestCopyRequest()) {
        setCopyResult({ list: listToCopy, status: 'copied', text: '' });
      }
    } catch {
      if (isLatestCopyRequest()) {
        setCopyResult({ list: listToCopy, status: 'failed', text: listText });
      }
    } finally {
      if (isLatestCopyRequest()) {
        setCopyingList(null);
      }
    }
  };

  useEffect(() => {
    // The fallback remounts after a reload, so reselect once loading ends.
    if (!loading && currentCopyResult?.status === 'failed') {
      manualCopyRef.current?.focus();
      manualCopyRef.current?.select();
    }
  }, [currentCopyResult, loading]);

  const formatDate = (dateString: string): string => {
    return new Date(dateString).toLocaleDateString('en-US', {
      weekday: 'long',
      year: 'numeric',
      month: 'long',
      day: 'numeric',
    });
  };

  return (
    <Container size="lg">
      <Stack gap={6}>
        {/* Page header */}
        <div className="flex items-center justify-between">
          <h1 className="text-2xl font-bold text-gray-900">Grocery List</h1>
        </div>

        {/* Date selection and generation */}
        <Card variant="default">
          <div className="p-6">
            <h2 className="mb-4 text-lg font-semibold">
              Generate Grocery List
            </h2>

            <div className="mb-6 grid grid-cols-1 gap-4 md:grid-cols-2">
              <div className="flex flex-col">
                <label
                  htmlFor="start-date"
                  className="mb-1 text-sm font-medium text-gray-700"
                >
                  Start Date
                </label>
                <input
                  id="start-date"
                  type="date"
                  value={startDate}
                  onChange={(e) => setStartDate(e.target.value)}
                  className="w-full rounded-md border border-gray-300 bg-white px-3 py-2 text-base transition-colors outline-none focus:border-blue-500 focus:ring-2 focus:ring-blue-500"
                />
              </div>
              <div className="flex flex-col">
                <label
                  htmlFor="end-date"
                  className="mb-1 text-sm font-medium text-gray-700"
                >
                  End Date
                </label>
                <input
                  id="end-date"
                  type="date"
                  value={endDate}
                  onChange={(e) => setEndDate(e.target.value)}
                  className="w-full rounded-md border border-gray-300 bg-white px-3 py-2 text-base transition-colors outline-none focus:border-blue-500 focus:ring-2 focus:ring-blue-500"
                />
              </div>
            </div>

            <div className="flex justify-end">
              <Button
                variant="primary"
                onClick={handleGenerateList}
                disabled={loading || !startDate || !endDate}
              >
                {loading ? 'Updating...' : 'Update Grocery List'}
              </Button>
            </div>
          </div>
        </Card>

        {/* Loading state */}
        {loading && (
          <Card variant="default">
            <div className="flex justify-center py-12">
              <LoadingSpinner />
            </div>
          </Card>
        )}

        {/* Error state */}
        {error && (
          <Card variant="default">
            <div className="p-6 text-center">
              <p className="mb-4 text-red-500">
                Failed to generate grocery list: {error.message}
              </p>
              <Button variant="secondary" onClick={handleGenerateList}>
                Try Again
              </Button>
            </div>
          </Card>
        )}

        {/* Grocery list results */}
        {groceryList && !loading && (
          <Card variant="default">
            <div className="p-6">
              <div className="mb-6 flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
                <div>
                  <h2 className="text-lg font-semibold">Your Grocery List</h2>
                  <p className="text-sm text-gray-600">
                    {formatDate(groceryList.start_date)} -{' '}
                    {formatDate(groceryList.end_date)}
                  </p>
                  <p className="text-sm text-gray-600">
                    Based on {groceryList.total_meals} planned meal
                    {groceryList.total_meals !== 1 ? 's' : ''}
                  </p>
                </div>

                {groceryList.ingredients.length > 0 && (
                  <div className="flex flex-wrap justify-end gap-2">
                    <Button
                      variant="primary"
                      onClick={handleCopyList}
                      disabled={isCopyingCurrentList}
                    >
                      {isCopyingCurrentList ? 'Copying...' : 'Copy list'}
                    </Button>
                    <Button variant="secondary" onClick={handleExportCSV}>
                      Export CSV
                    </Button>
                  </div>
                )}
              </div>

              {currentCopyResult?.status === 'copied' && (
                <p className="mb-4 text-sm text-green-700" role="status">
                  List copied. Paste it into AnyList or OurGroceries when you’re
                  ready.
                </p>
              )}
              {currentCopyResult?.status === 'failed' && (
                <div className="mb-6 space-y-2">
                  <p className="text-sm text-red-700" role="alert">
                    Couldn’t copy automatically. The list is selected below so
                    you can copy it manually.
                  </p>
                  <textarea
                    ref={manualCopyRef}
                    aria-label="Grocery list text to copy manually"
                    className="min-h-32 w-full rounded-md border border-gray-300 p-3 text-sm"
                    readOnly
                    value={currentCopyResult.text}
                  />
                </div>
              )}

              {groceryList.ingredients.length === 0 ? (
                <div className="py-8 text-center">
                  <p className="text-lg text-gray-500">No ingredients found</p>
                  <p className="mt-2 text-sm text-gray-400">
                    Try selecting a different date range or adding recipes to
                    your meal plan.
                  </p>
                </div>
              ) : (
                <div className="overflow-x-auto">
                  <table className="min-w-full divide-y divide-gray-200">
                    <thead className="bg-gray-50">
                      <tr>
                        <th className="px-6 py-3 text-left text-xs font-medium tracking-wider text-gray-500 uppercase">
                          Ingredient
                        </th>
                        <th className="px-6 py-3 text-left text-xs font-medium tracking-wider text-gray-500 uppercase">
                          Quantity
                        </th>
                        <th className="px-6 py-3 text-left text-xs font-medium tracking-wider text-gray-500 uppercase">
                          Used In
                        </th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-gray-200 bg-white">
                      {groceryList.ingredients.map((ingredient) => (
                        <tr key={ingredient.id} className="hover:bg-gray-50">
                          <td className="px-6 py-4 whitespace-nowrap">
                            <div className="text-sm font-medium text-gray-900">
                              {ingredient.name}
                            </div>
                          </td>
                          <td className="px-6 py-4 whitespace-nowrap">
                            <div className="text-sm text-gray-900">
                              {formatQuantity(ingredient.quantity_value)}{' '}
                              {ingredient.quantity_unit}
                            </div>
                          </td>
                          <td className="px-6 py-4">
                            <div className="text-sm text-gray-900">
                              {ingredient.recipes.join(', ')}
                            </div>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}

              {groceryList.ingredients.length > 0 && (
                <section
                  aria-labelledby="grocery-list-sharing"
                  className="mt-6 rounded-md bg-gray-50 p-4"
                >
                  <h3
                    id="grocery-list-sharing"
                    className="mb-2 font-medium text-gray-900"
                  >
                    Use this list in another app
                  </h3>
                  <ul className="space-y-2 text-sm text-gray-700">
                    <li>
                      <strong>AnyList:</strong> Open your list in the mobile app
                      or on AnyList.com and paste the copied lines into the item
                      entry field. Using AnyList.com on desktop requires AnyList
                      Complete.{' '}
                      <a
                        href="https://www.anylist.com/"
                        target="_blank"
                        rel="noopener noreferrer"
                        className="font-medium text-blue-700 underline hover:text-blue-800"
                      >
                        Open AnyList website
                        <span className="sr-only"> (opens in a new tab)</span>
                      </a>
                    </li>
                    <li>
                      <strong>OurGroceries:</strong> On the OurGroceries
                      website, use its import option to paste the copied lines
                      into a list.{' '}
                      <a
                        href="https://www.ourgroceries.com/"
                        target="_blank"
                        rel="noopener noreferrer"
                        className="font-medium text-blue-700 underline hover:text-blue-800"
                      >
                        Open OurGroceries website
                        <span className="sr-only"> (opens in a new tab)</span>
                      </a>
                    </li>
                  </ul>
                  <p className="mt-2 text-xs text-gray-600">
                    Quantities and units stay in the item text; whether an app
                    separates them into quantity fields may vary. Copying stays
                    on your device—nothing is sent to either service.
                  </p>
                </section>
              )}
            </div>
          </Card>
        )}
      </Stack>
    </Container>
  );
}

export default GroceryListPage;
