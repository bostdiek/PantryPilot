import { useEffect, useRef, useState, type FC, type FormEvent } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { createMealEntry } from '../api/endpoints/mealPlans';
import { getRecipeById } from '../api/endpoints/recipes';
import { AddByPhotoModal } from '../components/recipes/AddByPhotoModal';
import { AddByUrlModal } from '../components/recipes/AddByUrlModal';
import {
  DuplicateRecipeModal,
  type SimilarRecipeMatch,
} from '../components/recipes/DuplicateRecipeModal';
import { PasteSplitModal } from '../components/recipes/PasteSplitModal';
import { Button } from '../components/ui/Button';
import { Card } from '../components/ui/Card';
import { Container } from '../components/ui/Container';
import { ErrorMessage } from '../components/ui/ErrorMessage';
import TrashIcon from '../components/ui/icons/trash.svg?react';
import { Input } from '../components/ui/Input';
import { LoadingSpinner } from '../components/ui/LoadingSpinner';
import { Select, type SelectOption } from '../components/ui/Select';
import { Textarea } from '../components/ui/Textarea';
import { useToast } from '../components/ui/useToast';
import { usePasteSplit } from '../hooks/usePasteSplit';
import { useUnsavedChanges } from '../hooks/useUnsavedChanges';
import { logger } from '../lib/logger';
import { useChatStore } from '../stores/useChatStore';
import { useRecipeStore } from '../stores/useRecipeStore';
import { useAuthStore } from '../stores/useAuthStore';
import type { Ingredient } from '../types/Ingredients';
import type { Recipe } from '../types/Recipe';
import {
  RECIPE_CATEGORIES,
  RECIPE_DIFFICULTIES,
  type RecipeCategory,
  type RecipeDifficulty,
} from '../types/Recipe';
import {
  getMealProposalInstanceId,
  markMealProposalAddedToPlan,
  markMealProposalRetryableAddFailure,
  markMealProposalSavedToBook,
} from '../utils/mealProposalStatus';
import { saveRecipeOffline } from '../utils/offlineSync';
import { useApiHealth } from '../utils/useApiHealth';
import {
  registerRecipeDraft,
  takeRecoveredRecipeDraft,
} from '../utils/sessionRecovery';

// Sanitize errors before showing to users to avoid leaking internal details.
function sanitizeErrorMessage(
  err: unknown,
  fallback = 'An unexpected error occurred. Please try again.'
) {
  // Only log full error in development mode to avoid leaking sensitive info in production
  if (import.meta.env.DEV) {
    logger.error('Sanitized error (original):', err);
  }

  if (err instanceof Error) {
    const raw = err.message || fallback;
    // Remove newlines and excessive whitespace
    const single = raw.replace(/\s+/g, ' ').trim();
    // If it looks like a stack trace or contains likely secrets, return fallback
    if (/stack|trace|token=|password|secret|sql|exception/i.test(single)) {
      return fallback;
    }
    // Limit length to avoid exposing long internal messages
    if (single.length > 200) return `${single.slice(0, 200)}...`;
    return single;
  }

  return fallback;
}

// Create options for the Select component
const categoryOptions: SelectOption[] = RECIPE_CATEGORIES.map((cat) => ({
  id: cat,
  name: cat.charAt(0).toUpperCase() + cat.slice(1), // Capitalize first letter
}));

const difficultyOptions: SelectOption[] = RECIPE_DIFFICULTIES.map((diff) => ({
  id: diff,
  name: diff.charAt(0).toUpperCase() + diff.slice(1), // Capitalize first letter
}));

const RecipesNewPage: FC = () => {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const { success, info } = useToast();
  const {
    addRecipe,
    formSuggestion,
    isAISuggestion,
    clearFormSuggestion,
    duplicateInfo,
    forceCreateRecipe,
    clearDuplicateState,
  } = useRecipeStore();
  const recoveryUserId = useAuthStore((state) => state.user?.id);
  const [showAISuggestion, setShowAISuggestion] = useState(true);
  const [title, setTitle] = useState('');
  const [description, setDescription] = useState('');
  const [category, setCategory] = useState<SelectOption>(
    categoryOptions.find((c) => c.id === 'dinner') || categoryOptions[0]
  );
  const [difficulty, setDifficulty] = useState<SelectOption>(
    difficultyOptions.find((d) => d.id === 'medium') || difficultyOptions[0]
  );
  const [prepTime, setPrepTime] = useState(0);
  const [cookTime, setCookTime] = useState(0);
  const [servingMin, setServingMin] = useState(1);
  const [servingMax, setServingMax] = useState<number | undefined>(undefined);
  const [ethnicity, setEthnicity] = useState('');
  const [ovenTemperatureF, setOvenTemperatureF] = useState<number | undefined>(
    undefined
  );
  const [userNotes, setUserNotes] = useState('');
  const [linkSource, setLinkSource] = useState<string | undefined>(undefined);
  const [ingredients, setIngredients] = useState<Ingredient[]>([
    {
      name: '',
      quantity_value: undefined,
      quantity_unit: '',
      prep: {},
      is_optional: false,
    },
  ]);
  const [instructions, setInstructions] = useState(['']);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [isAddByUrlModalOpen, setIsAddByUrlModalOpen] = useState(false);
  const [isAddByPhotoModalOpen, setIsAddByPhotoModalOpen] = useState(false);
  const [prefillUrlForModal, setPrefillUrlForModal] = useState<
    string | undefined
  >(undefined);

  // Check for URL parameter to auto-open AddByUrl modal
  // Also check for title param to prefill the form
  useEffect(() => {
    const urlParam = searchParams.get('url');
    const titleParam = searchParams.get('title');

    if (urlParam) {
      logger.debug('Auto-opening AddByUrl modal with URL:', urlParam);
      setPrefillUrlForModal(urlParam);
      setIsAddByUrlModalOpen(true);
      // Clear the URL parameter from the address bar (keep mealPlan params)
      setSearchParams((prev) => {
        prev.delete('url');
        prev.delete('title');
        return prev;
      });
    } else if (titleParam) {
      // No URL but we have a title - prefill the form directly
      logger.debug('Prefilling title from URL param:', titleParam);
      setTitle(titleParam);
      // Clear the title param from the address bar (keep mealPlan params)
      setSearchParams((prev) => {
        prev.delete('title');
        return prev;
      });
    }
  }, [searchParams, setSearchParams]);

  // Duplicate modal state
  const [isDuplicateModalOpen, setIsDuplicateModalOpen] = useState(false);
  const [isCreatingAnyway, setIsCreatingAnyway] = useState(false);
  const [existingRecipe, setExistingRecipe] = useState<Recipe | null>(null);
  const [similarRecipes, setSimilarRecipes] = useState<SimilarRecipeMatch[]>(
    []
  );

  // Shared paste handling hook
  const {
    pasteSplitModal,
    handleInstructionPaste,
    handlePasteSplitConfirm,
    handlePasteAsSingle,
    handlePasteSplitCancel,
    closePasteSplitModal,
    updatePasteSplitSteps,
  } = usePasteSplit({
    onInsertSteps: (
      targetIndex: number,
      steps: string[],
      replaceEmpty?: boolean
    ) => {
      // Guard against invalid index
      if (targetIndex < 0 || targetIndex >= instructions.length) {
        logger.warn(
          `Invalid target index ${targetIndex}, appending steps instead`
        );
        setInstructions((prev) => [
          ...prev,
          ...steps.filter((s) => s.trim() !== ''),
        ]);
        return;
      }

      const newInstructions = [...instructions];

      // If replaceEmpty is true and target step is empty, replace it
      if (replaceEmpty && newInstructions[targetIndex].trim() === '') {
        newInstructions.splice(
          targetIndex,
          1,
          ...steps.filter((s) => s.trim() !== '')
        );
      } else {
        // Insert steps after the current index
        newInstructions.splice(
          targetIndex + 1,
          0,
          ...steps.filter((s) => s.trim() !== '')
        );
      }

      setInstructions(newInstructions);
    },
    onReplaceStep: (targetIndex: number, content: string) => {
      // Guard against invalid index
      if (targetIndex < 0 || targetIndex >= instructions.length) {
        logger.warn(`Invalid target index ${targetIndex}, cannot replace step`);
        return;
      }

      const newInstructions = [...instructions];
      newInstructions[targetIndex] = content;
      setInstructions(newInstructions);
    },
    getCurrentStepValue: (index: number) => {
      return instructions[index] || '';
    },
  });

  // Use the custom hook instead of direct useEffect
  const { isApiOnline } = useApiHealth();
  const apiUnavailable = !isApiOnline;

  // Prefill form from AI suggestion when available
  // Use a ref to track if we've already prefilled to avoid clearing prematurely
  const hasPrefilledRef = useRef(false);

  useEffect(() => {
    if (formSuggestion && !hasPrefilledRef.current) {
      logger.debug('Prefilling form from AI suggestion:', formSuggestion);
      hasPrefilledRef.current = true;

      // Prefill all fields
      setTitle(formSuggestion.title || '');
      setDescription(formSuggestion.description || '');
      setCategory(
        categoryOptions.find((c) => c.id === formSuggestion.category) ||
          categoryOptions[0]
      );
      setDifficulty(
        difficultyOptions.find((d) => d.id === formSuggestion.difficulty) ||
          difficultyOptions[0]
      );
      setPrepTime(formSuggestion.prep_time_minutes || 0);
      setCookTime(formSuggestion.cook_time_minutes || 0);
      setServingMin(formSuggestion.serving_min || 1);
      setServingMax(formSuggestion.serving_max);
      setEthnicity(formSuggestion.ethnicity || '');
      setOvenTemperatureF(formSuggestion.oven_temperature_f);
      setUserNotes(formSuggestion.user_notes || '');
      setLinkSource(formSuggestion.link_source);

      // Prefill ingredients
      if (formSuggestion.ingredients && formSuggestion.ingredients.length > 0) {
        setIngredients(formSuggestion.ingredients);
      }

      // Prefill instructions
      if (
        formSuggestion.instructions &&
        formSuggestion.instructions.length > 0
      ) {
        setInstructions(formSuggestion.instructions);
      }
    }
  }, [formSuggestion]);

  useEffect(() => {
    if (!recoveryUserId) return;
    const draft = takeRecoveredRecipeDraft(
      window.location.pathname + window.location.search,
      recoveryUserId
    );
    if (!draft) return;
    setTitle(draft.title);
    setDescription(draft.description ?? '');
    setCategory(
      categoryOptions.find((option) => option.id === draft.category)!
    );
    setDifficulty(
      difficultyOptions.find((option) => option.id === draft.difficulty)!
    );
    setPrepTime(draft.prep_time_minutes);
    setCookTime(draft.cook_time_minutes);
    setServingMin(draft.serving_min);
    setServingMax(draft.serving_max);
    setEthnicity(draft.ethnicity ?? '');
    setOvenTemperatureF(draft.oven_temperature_f);
    setUserNotes(draft.user_notes ?? '');
    setLinkSource(draft.link_source);
    setIngredients(draft.ingredients);
    setInstructions(draft.instructions);
  }, [recoveryUserId]);

  useEffect(
    () =>
      registerRecipeDraft(() => ({
        title,
        description,
        category: category.id as RecipeCategory,
        difficulty: difficulty.id as RecipeDifficulty,
        prep_time_minutes: prepTime,
        cook_time_minutes: cookTime,
        serving_min: servingMin,
        serving_max: servingMax,
        ethnicity,
        oven_temperature_f: ovenTemperatureF,
        user_notes: userNotes,
        link_source: linkSource,
        ingredients,
        instructions,
      })),
    [
      title,
      description,
      category,
      difficulty,
      prepTime,
      cookTime,
      servingMin,
      servingMax,
      ethnicity,
      ovenTemperatureF,
      userNotes,
      linkSource,
      ingredients,
      instructions,
    ]
  );

  // Clean up suggestion when component unmounts
  useEffect(() => {
    return () => {
      if (formSuggestion) {
        clearFormSuggestion();
      }
    };
  }, [formSuggestion, clearFormSuggestion]);

  // Handle duplicate detection - open modal and fetch full recipe details
  useEffect(() => {
    if (duplicateInfo) {
      const fetchDuplicateDetails = async () => {
        try {
          // If there's an exact match, fetch the full recipe
          if (duplicateInfo.existing_recipe_id) {
            const recipe = await getRecipeById(
              duplicateInfo.existing_recipe_id
            );
            setExistingRecipe(recipe);
            setSimilarRecipes([]);
          }
          // If there are similar recipes, fetch their details
          else if (
            duplicateInfo.similar_recipes &&
            duplicateInfo.similar_recipes.length > 0
          ) {
            const similarMatches: SimilarRecipeMatch[] = await Promise.all(
              duplicateInfo.similar_recipes.map(async (match) => {
                const recipe = await getRecipeById(match.id);
                return { recipe, similarity: match.similarity };
              })
            );
            setSimilarRecipes(similarMatches);
            setExistingRecipe(null);
          }
          setIsDuplicateModalOpen(true);
        } catch (err) {
          logger.error('Failed to fetch duplicate recipe details:', err);
          // If we can't fetch details, show the modal anyway with basic info
          setIsDuplicateModalOpen(true);
        }
      };

      fetchDuplicateDetails();
    }
  }, [duplicateInfo]);

  // Duplicate modal handlers
  const handleViewExisting = (recipeId: string) => {
    clearDuplicateState();
    setIsDuplicateModalOpen(false);
    navigate(`/recipes/${recipeId}`);
  };

  const handleCreateAnyway = async () => {
    setIsCreatingAnyway(true);
    try {
      const result = await forceCreateRecipe();
      if (result) {
        success('Recipe created successfully!');
        clearDuplicateState();
        setIsDuplicateModalOpen(false);
        navigate('/recipes');
      } else {
        setError('Failed to create recipe. Please try again.');
        setIsDuplicateModalOpen(false);
      }
    } catch (err) {
      logger.error('Failed to force create recipe:', err);
      setError(
        sanitizeErrorMessage(err, 'Failed to create recipe. Please try again.')
      );
      setIsDuplicateModalOpen(false);
    } finally {
      setIsCreatingAnyway(false);
    }
  };

  const handleDuplicateModalClose = () => {
    if (!isCreatingAnyway) {
      clearDuplicateState();
      setIsDuplicateModalOpen(false);
      info('Recipe creation cancelled.');
    }
  };

  // Check if there are unsaved changes
  const hasUnsavedChanges =
    title.trim() !== '' ||
    description.trim() !== '' ||
    prepTime > 0 ||
    cookTime > 0 ||
    ethnicity.trim() !== '' ||
    userNotes.trim() !== '' ||
    ingredients.some((ing) => ing.name.trim() !== '') ||
    instructions.some((inst) => inst.trim() !== '');

  // Block navigation if there are unsaved changes
  useUnsavedChanges(hasUnsavedChanges && !isSubmitting);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();

    // Clear previous errors
    setError(null);
    setIsSubmitting(true);

    // Filter out empty instructions and ingredients
    const filteredInstructions = instructions.filter(
      (step) => step.trim() !== ''
    );
    const filteredIngredients = ingredients.filter(
      (ing) => ing.name.trim() !== ''
    );

    // Client-side validation: require at least one ingredient and one instruction
    if (filteredIngredients.length === 0) {
      setError('Please add at least one ingredient.');
      setIsSubmitting(false);
      return;
    }

    if (filteredInstructions.length === 0) {
      setError('Please add at least one instruction.');
      setIsSubmitting(false);
      return;
    }

    // If API is unavailable, store data locally and show message
    if (apiUnavailable) {
      try {
        const recipeData = {
          title,
          description,
          category: category.id as RecipeCategory,
          difficulty: difficulty.id as RecipeDifficulty,
          prep_time_minutes: prepTime,
          cook_time_minutes: cookTime,
          serving_min: servingMin,
          serving_max: servingMax,
          ethnicity: ethnicity || undefined,
          oven_temperature_f: ovenTemperatureF,
          user_notes: userNotes || undefined,
          link_source: linkSource,
          instructions: filteredInstructions,
          ingredients: filteredIngredients.map((ing) => ({
            name: ing.name,
            quantity_value: ing.quantity_value,
            quantity_unit: ing.quantity_unit || undefined,
            prep:
              ing.prep && (ing.prep.method || ing.prep.size_descriptor)
                ? {
                    method: ing.prep.method,
                    size_descriptor: ing.prep.size_descriptor,
                  }
                : undefined,
            is_optional: ing.is_optional || false,
          })),
        } as const;

        saveRecipeOffline(recipeData);

        setError(
          'API is currently unavailable. Your recipe has been saved locally and will be synced when connection is restored.'
        );
        setTimeout(() => navigate('/recipes'), 3000);
      } catch (err) {
        logger.error('Failed to save recipe locally:', err);
        setError('Unable to save recipe. Please try again later.');
      } finally {
        setIsSubmitting(false);
      }
      return;
    }

    try {
      // Create the recipe data object matching the backend schema
      const recipeData = {
        title,
        description,
        category: category.id as RecipeCategory,
        difficulty: difficulty.id as RecipeDifficulty,
        prep_time_minutes: prepTime,
        cook_time_minutes: cookTime,
        serving_min: servingMin,
        serving_max: servingMax,
        ethnicity: ethnicity || undefined,
        oven_temperature_f: ovenTemperatureF,
        user_notes: userNotes || undefined,
        link_source: linkSource,
        instructions: filteredInstructions,
        ingredients: filteredIngredients.map((ing) => ({
          name: ing.name,
          quantity_value: ing.quantity_value,
          quantity_unit: ing.quantity_unit || undefined,
          prep:
            ing.prep && (ing.prep.method || ing.prep.size_descriptor)
              ? {
                  method: ing.prep.method,
                  size_descriptor: ing.prep.size_descriptor,
                }
              : undefined,
          is_optional: ing.is_optional || false,
        })),
      };

      // Use the store to add the recipe
      const result = await addRecipe(recipeData);

      // Re-read duplicateInfo from the store: set when addRecipe encounters a 409.
      const currentDuplicateInfo = useRecipeStore.getState().duplicateInfo;
      const existingDuplicateRecipeId =
        currentDuplicateInfo?.existing_recipe_id ?? undefined;

      // Resolve the recipe ID: newly created, or an exact-duplicate's existing ID.
      const createdRecipeId: string | undefined =
        result && typeof result === 'object' && 'id' in result
          ? ((result as { id?: string | null }).id ?? undefined)
          : existingDuplicateRecipeId;

      // Only auto-proceed through the duplicate path when in the assistant / meal-plan
      // flow (proposalKey or mealPlanDate present). Outside that context let the
      // existing duplicate modal handle the UX as before.
      const proposalKey = searchParams.get('proposalKey');
      const mealPlanDate = searchParams.get('mealPlanDate');
      const isAssistantFlow = !!proposalKey || !!mealPlanDate;
      const isExistingDuplicate =
        !result && !!existingDuplicateRecipeId && isAssistantFlow;
      const proposalInstanceId = proposalKey
        ? getMealProposalInstanceId(proposalKey)
        : undefined;

      if (result || isExistingDuplicate) {
        // Clear duplicate state before navigating to prevent the duplicate-details
        // useEffect from firing after unmount and briefly opening the modal.
        if (isExistingDuplicate) {
          clearDuplicateState();
        }

        const chatConversationId =
          searchParams.get('chatConversationId') ?? undefined;
        const returnToAssistant =
          searchParams.get('returnToAssistant') === '1' ? true : false;
        const mealPlanDayLabel = searchParams.get('mealPlanDayLabel');
        const proposalReturnContext = proposalKey
          ? {
              proposalKey,
              returnToAssistant:
                searchParams.get('returnToAssistant') ?? undefined,
              chatConversationId,
              mealPlanDate: mealPlanDate ?? undefined,
              mealPlanDayLabel: mealPlanDayLabel ?? undefined,
            }
          : undefined;
        let nextPath: string = '/recipes';

        if (mealPlanDate && createdRecipeId) {
          // Send assistant message before attempting the meal entry so the user
          // sees accurate messaging about what is actually happening.
          if (proposalKey) {
            useChatStore
              .getState()
              .appendLocalAssistantMessage(
                isExistingDuplicate
                  ? 'This recipe is already in your recipe book. Adding it to your meal plan now.'
                  : 'Recipe saved to your recipe book. Adding it to your meal plan now.',
                chatConversationId
              );
          }
          try {
            await createMealEntry({
              plannedForDate: mealPlanDate,
              mealType: 'dinner',
              recipeId: createdRecipeId,
            });
            if (proposalKey) {
              markMealProposalAddedToPlan(proposalKey, {
                proposalInstanceId,
                recipeId: createdRecipeId,
                returnContext: proposalReturnContext,
              });
              useChatStore
                .getState()
                .appendLocalAssistantMessage(
                  `Added to your meal plan for ${mealPlanDayLabel || mealPlanDate}. What should we plan next?`,
                  chatConversationId
                );
            }
            success(
              isExistingDuplicate
                ? `Recipe already existed and was added to meal plan for ${mealPlanDayLabel || mealPlanDate}!`
                : `Recipe created and added to meal plan for ${mealPlanDayLabel || mealPlanDate}!`
            );

            if (returnToAssistant && chatConversationId) {
              info('Returning you to chat…');
              nextPath = `/assistant?conversationId=${encodeURIComponent(chatConversationId)}`;
            }
          } catch (mealPlanErr) {
            logger.error('Failed to add recipe to meal plan:', mealPlanErr);
            if (proposalKey) {
              markMealProposalRetryableAddFailure(proposalKey, {
                proposalInstanceId,
                recipeId: createdRecipeId,
                returnContext: proposalReturnContext,
                lastError: 'meal_entry_create_failed',
              });
              useChatStore
                .getState()
                .appendLocalAssistantMessage(
                  `I saved the recipe, but I couldn't add it to ${mealPlanDayLabel || mealPlanDate}. You can retry from the proposal card.`,
                  chatConversationId
                );
            }
            success(
              isExistingDuplicate
                ? 'Recipe already exists! However, we could not add it to your meal plan. You can retry from the assistant or add it manually from the Meal Plan page.'
                : 'Recipe created! However, we could not add it to your meal plan. You can retry from the assistant or add it manually from the Meal Plan page.'
            );

            if (returnToAssistant && chatConversationId) {
              info('Returning you to chat…');
              nextPath = `/assistant?conversationId=${encodeURIComponent(chatConversationId)}`;
            }
          }
        } else {
          // No meal plan date — just save the recipe.
          if (proposalKey) {
            markMealProposalSavedToBook(proposalKey, {
              proposalInstanceId,
              recipeId: createdRecipeId,
              returnContext: proposalReturnContext,
            });
            useChatStore
              .getState()
              .appendLocalAssistantMessage(
                isExistingDuplicate
                  ? 'This recipe is already in your recipe book.'
                  : 'Recipe saved to your recipe book. If you selected a meal plan day, I’ll add it next.',
                chatConversationId
              );
          }
          if (result) {
            success('Recipe created successfully!');
          }
        }

        navigate(nextPath);
      } else {
        setError('Failed to create recipe. Please try again.');
      }
    } catch (err) {
      logger.error('Failed to create recipe:', err);
      setError(
        sanitizeErrorMessage(err, 'Failed to create recipe. Please try again.')
      );
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <Container size="md">
      {/* AI Suggestion Indicator */}
      {isAISuggestion && showAISuggestion && (
        <div className="mt-6 rounded-lg border border-blue-200 bg-blue-50 p-4">
          <div className="flex items-start">
            <div className="shrink-0">
              <svg
                className="h-5 w-5 text-blue-400"
                fill="currentColor"
                viewBox="0 0 20 20"
              >
                <path
                  fillRule="evenodd"
                  d="M18 10a8 8 0 11-16 0 8 8 0 0116 0zm-7-4a1 1 0 11-2 0 1 1 0 012 0zM9 9a1 1 0 000 2v3a1 1 0 001 1h1a1 1 0 100-2v-3a1 1 0 00-1-1H9z"
                  clipRule="evenodd"
                />
              </svg>
            </div>
            <div className="ml-3 flex-1">
              <h3 className="text-sm font-medium text-blue-900">
                AI-Generated Recipe
              </h3>
              <p className="mt-1 text-sm text-blue-700">
                This recipe was extracted from a URL. Please review and edit as
                needed before saving.
              </p>
            </div>
            <div className="ml-4 shrink-0 self-start">
              <button
                type="button"
                aria-label="Close AI suggestion"
                onClick={() => setShowAISuggestion(false)}
                className="flex min-h-11 min-w-11 items-center justify-center rounded-md text-blue-700 hover:bg-blue-100 focus:ring-2 focus:ring-blue-300 focus:outline-none"
              >
                <span className="text-xl leading-none">×</span>
              </button>
            </div>
          </div>
        </div>
      )}
      <Card variant="default" noPadding className="mt-6 p-4 sm:p-6">
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
          <h1 className="text-2xl font-bold">Create New Recipe</h1>
          {!isAISuggestion && (
            <div className="flex space-x-2">
              <Button
                variant="secondary"
                className="min-h-11"
                onClick={() => setIsAddByPhotoModalOpen(true)}
              >
                📷 Photo
              </Button>
              <Button
                variant="secondary"
                className="min-h-11"
                onClick={() => setIsAddByUrlModalOpen(true)}
              >
                🔗 URL
              </Button>
            </div>
          )}
        </div>

        {apiUnavailable && (
          <div className="mb-4">
            <ErrorMessage message="⚠️ Backend service unavailable — recipe will be saved locally until connection is restored." />
          </div>
        )}

        {/* Render validation/server errors here so tests and screen readers can see them */}
        {error && (
          <div className="mb-4">
            <ErrorMessage message={error} />
          </div>
        )}

        <form
          onSubmit={handleSubmit}
          className="space-y-6"
          data-session-recovery="structured"
        >
          {/* Name & Description */}
          <Input
            label="Recipe Name"
            value={title}
            onChange={setTitle}
            placeholder="Enter recipe name"
            required
          />
          <Input
            label="Description"
            value={description}
            onChange={setDescription}
            placeholder="Brief description of the recipe"
          />

          {/* Category and Difficulty */}
          <div className="grid grid-cols-2 gap-4">
            <Select
              label="Category"
              options={categoryOptions}
              value={category}
              onChange={setCategory}
            />

            <Select
              label="Difficulty"
              options={difficultyOptions}
              value={difficulty}
              onChange={setDifficulty}
            />
          </div>

          {/* Prep, Cook, Servings */}
          <div className="grid grid-cols-2 gap-4 sm:grid-cols-4">
            <Input
              label="Prep (min)"
              type="number"
              value={prepTime.toString()}
              onChange={(v) => setPrepTime(Number(v))}
            />
            <Input
              label="Cook (min)"
              type="number"
              value={cookTime.toString()}
              onChange={(v) => setCookTime(Number(v))}
            />
            <Input
              label="Min Servings"
              type="number"
              value={servingMin.toString()}
              onChange={(v) => setServingMin(Number(v))}
            />
            <Input
              label="Max Servings"
              type="number"
              value={servingMax?.toString() ?? ''}
              onChange={(v) => setServingMax(v ? Number(v) : undefined)}
              placeholder="Optional"
            />
          </div>

          {/* Additional Recipe Information */}
          <div className="grid grid-cols-2 gap-4">
            <Input
              label="Ethnicity/Cuisine"
              value={ethnicity}
              onChange={setEthnicity}
              placeholder="e.g., Italian, Mexican, etc."
            />
            <Input
              label="Oven Temperature (°F)"
              type="number"
              value={ovenTemperatureF?.toString() ?? ''}
              onChange={(v) => setOvenTemperatureF(v ? Number(v) : undefined)}
              placeholder="Optional"
            />
          </div>

          {/* Notes */}
          <div className="grid grid-cols-1 gap-4">
            <Input
              label="Notes"
              value={userNotes}
              onChange={setUserNotes}
              placeholder="Any additional notes about this recipe"
            />
          </div>

          {/* Ingredients List */}
          <div className="space-y-2">
            <h2 className="text-lg font-semibold">Ingredients</h2>
            {ingredients.map((ing, idx) => (
              <div
                key={idx}
                className="flex flex-col items-stretch gap-2 rounded-md border border-gray-200 p-3 lg:flex-row lg:items-end lg:gap-4"
              >
                <div className="grid min-w-0 flex-1 grid-cols-2 items-end gap-2 lg:grid-cols-4">
                  <Input
                    label={`Ingredient ${idx + 1}`}
                    className="col-span-2 min-w-0"
                    value={ing.name}
                    onChange={(v) => {
                      const list = [...ingredients];
                      list[idx] = { ...list[idx], name: v };
                      setIngredients(list);
                    }}
                    placeholder={`e.g., Onion`}
                  />
                  <Input
                    label="Qty"
                    type="number"
                    className="min-w-0"
                    value={ing.quantity_value?.toString() ?? ''}
                    onChange={(v) => {
                      const list = [...ingredients];
                      const val = v === '' ? undefined : Number(v);
                      list[idx] = { ...list[idx], quantity_value: val };
                      setIngredients(list);
                    }}
                    placeholder="1"
                  />
                  <Input
                    label="Unit"
                    className="min-w-0"
                    value={ing.quantity_unit ?? ''}
                    onChange={(v) => {
                      const list = [...ingredients];
                      list[idx] = { ...list[idx], quantity_unit: v };
                      setIngredients(list);
                    }}
                    placeholder="count, cup, g"
                  />
                  <Input
                    label="Method"
                    className="min-w-0"
                    value={ing.prep?.method ?? ''}
                    onChange={(v) => {
                      const list = [...ingredients];
                      list[idx] = {
                        ...list[idx],
                        prep: { ...(list[idx].prep || {}), method: v },
                      };
                      setIngredients(list);
                    }}
                    placeholder="chopped, sliced"
                  />
                  <Input
                    label="Size"
                    className="min-w-0"
                    value={ing.prep?.size_descriptor ?? ''}
                    onChange={(v) => {
                      const list = [...ingredients];
                      list[idx] = {
                        ...list[idx],
                        prep: { ...(list[idx].prep || {}), size_descriptor: v },
                      };
                      setIngredients(list);
                    }}
                    placeholder="small, medium, large"
                  />
                </div>
                {ingredients.length > 1 && (
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    iconOnly
                    className="min-h-11 min-w-11 shrink-0 self-end p-2 text-red-500 hover:bg-red-50 hover:text-red-700"
                    onClick={() => {
                      const list = [...ingredients];
                      list.splice(idx, 1);
                      setIngredients(list);
                    }}
                    aria-label={`Remove ingredient ${idx + 1}`}
                    leftIconSvg={TrashIcon}
                  >
                    <span className="sr-only">Remove</span>
                  </Button>
                )}
              </div>
            ))}
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="min-h-11"
              onClick={() =>
                setIngredients([
                  ...ingredients,
                  {
                    name: '',
                    quantity_value: undefined,
                    quantity_unit: '',
                    prep: {},
                    is_optional: false,
                  },
                ])
              }
            >
              + Add Ingredient
            </Button>
          </div>

          {/* Instructions List */}
          <div className="space-y-2">
            <h2 className="text-lg font-semibold">Instructions</h2>
            {instructions.map((step, idx) => (
              <div key={idx} className="rounded-md border border-gray-200 p-3">
                <div className="space-y-1">
                  <label
                    className="block text-sm font-medium text-gray-700"
                    htmlFor={`step-${idx}`}
                  >
                    Step {idx + 1}
                  </label>
                  <Textarea
                    id={`step-${idx}`}
                    autoResize
                    value={step}
                    rows={3}
                    maxLength={1000}
                    onPaste={(e) => handleInstructionPaste(e, idx)}
                    onChange={(e) => {
                      const list = [...instructions];
                      list[idx] = e.target.value;
                      setInstructions(list);
                    }}
                    placeholder={`Describe step ${idx + 1}...`}
                    aria-label={`Step ${idx + 1}`}
                  />
                </div>
                <div className="mt-1 flex items-center">
                  <button
                    type="button"
                    onClick={() => {
                      if (idx > 0) {
                        const list = [...instructions];
                        [list[idx], list[idx - 1]] = [list[idx - 1], list[idx]];
                        setInstructions(list);
                      }
                    }}
                    disabled={idx === 0}
                    className="flex min-h-11 min-w-11 items-center justify-center text-gray-500 hover:text-gray-700 disabled:cursor-not-allowed disabled:opacity-30"
                    aria-label={`Move step ${idx + 1} up`}
                  >
                    <svg
                      className="h-4 w-4"
                      fill="currentColor"
                      viewBox="0 0 20 20"
                    >
                      <path
                        fillRule="evenodd"
                        d="M14.707 12.707a1 1 0 01-1.414 0L10 9.414l-3.293 3.293a1 1 0 01-1.414-1.414l4-4a1 1 0 011.414 0l4 4a1 1 0 010 1.414z"
                        clipRule="evenodd"
                      />
                    </svg>
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      if (idx < instructions.length - 1) {
                        const list = [...instructions];
                        [list[idx], list[idx + 1]] = [list[idx + 1], list[idx]];
                        setInstructions(list);
                      }
                    }}
                    disabled={idx === instructions.length - 1}
                    className="flex min-h-11 min-w-11 items-center justify-center text-gray-500 hover:text-gray-700 disabled:cursor-not-allowed disabled:opacity-30"
                    aria-label={`Move step ${idx + 1} down`}
                  >
                    <svg
                      className="h-4 w-4"
                      fill="currentColor"
                      viewBox="0 0 20 20"
                    >
                      <path
                        fillRule="evenodd"
                        d="M5.293 7.293a1 1 0 011.414 0L10 10.586l3.293-3.293a1 1 0 111.414 1.414l-4 4a1 1 0 01-1.414 0l-4-4a1 1 0 010-1.414z"
                        clipRule="evenodd"
                      />
                    </svg>
                  </button>
                  {instructions.length > 1 && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      iconOnly
                      className="ml-auto min-h-11 min-w-11 p-2 text-red-500 hover:bg-red-50 hover:text-red-700"
                      onClick={() => {
                        const list = [...instructions];
                        list.splice(idx, 1);
                        setInstructions(list);
                      }}
                      aria-label={`Remove step ${idx + 1}`}
                      leftIconSvg={TrashIcon}
                    >
                      <span className="sr-only">Remove</span>
                    </Button>
                  )}
                </div>
              </div>
            ))}
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="min-h-11"
              onClick={() => setInstructions([...instructions, ''])}
            >
              + Add Step
            </Button>
          </div>

          {/* Actions */}
          <div className="flex flex-wrap items-center justify-end gap-2">
            <Button
              type="button"
              variant="ghost"
              className="min-h-11"
              onClick={() => navigate('/recipes')}
              disabled={isSubmitting}
            >
              Cancel
            </Button>
            <Button
              type="submit"
              variant="primary"
              className="min-h-11"
              disabled={isSubmitting}
            >
              {isSubmitting ? (
                <div className="flex items-center space-x-2">
                  <LoadingSpinner />
                  <span>Saving...</span>
                </div>
              ) : (
                'Save Recipe'
              )}
            </Button>
          </div>
        </form>

        {/* Paste Split Modal */}
        <PasteSplitModal
          isOpen={pasteSplitModal.isOpen}
          onClose={closePasteSplitModal}
          onConfirm={handlePasteSplitConfirm}
          onCancel={handlePasteSplitCancel}
          onPasteAsSingle={handlePasteAsSingle}
          candidateSteps={pasteSplitModal.candidateSteps}
          originalContent={pasteSplitModal.originalContent}
          onStepsChange={updatePasteSplitSteps}
        />

        {/* Add by URL Modal */}
        <AddByUrlModal
          isOpen={isAddByUrlModalOpen}
          onClose={() => {
            setIsAddByUrlModalOpen(false);
            setPrefillUrlForModal(undefined);
          }}
          prefillUrl={prefillUrlForModal}
        />

        {/* Add by Photo Modal */}
        <AddByPhotoModal
          isOpen={isAddByPhotoModalOpen}
          onClose={() => setIsAddByPhotoModalOpen(false)}
        />

        {/* Duplicate Recipe Modal */}
        <DuplicateRecipeModal
          isOpen={isDuplicateModalOpen}
          onClose={handleDuplicateModalClose}
          duplicateType={
            duplicateInfo?.existing_recipe_id ? 'exact' : 'similar'
          }
          existingRecipe={existingRecipe ?? undefined}
          similarRecipes={similarRecipes}
          onViewExisting={handleViewExisting}
          onCreateAnyway={handleCreateAnyway}
          isCreatingAnyway={isCreatingAnyway}
        />
      </Card>
    </Container>
  );
};

export default RecipesNewPage;
