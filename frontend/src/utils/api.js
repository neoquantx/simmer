/**
 * Simmer API Client
 * Connects to the backend at /api with consistent session headers, cookies, and error parsing.
 */

const BASE_URL = '/api';

async function handleResponse(response) {
  const contentType = response.headers.get('content-type') || '';
  let data = null;

  if (contentType.includes('application/json')) {
    try {
      data = await response.json();
    } catch {
      data = null;
    }
  } else {
    const text = await response.text();
    try {
      data = JSON.parse(text);
    } catch {
      data = { message: text };
    }
  }

  if (!response.ok) {
    const errorMessage =
      (data && (data.error || data.detail || data.message)) ||
      `Request failed with status ${response.status}`;
    const error = new Error(errorMessage);
    error.status = response.status;
    error.data = data;
    throw error;
  }

  return data;
}

async function apiFetch(path, options = {}, sessionId = '') {
  const { headers: customHeaders = {}, ...rest } = options;
  const headers = {
    Accept: 'application/json',
    ...customHeaders,
  };
  if (sessionId) {
    headers['X-Session-ID'] = sessionId;
  }

  const response = await fetch(`${BASE_URL}${path}`, {
    credentials: 'include',
    ...rest,
    headers,
  });
  return handleResponse(response);
}

function buildSessionQuery(sessionId) {
  if (!sessionId) return '';
  const params = new URLSearchParams({ session_id: sessionId });
  return `?${params.toString()}`;
}

function buildImageFormData(imageFile, sessionId = '') {
  const formData = new FormData();
  formData.append('image', imageFile);
  if (sessionId) {
    formData.append('session_id', sessionId);
  }
  return formData;
}

export function suggestRecipes(
  ingredients = [],
  dislikes = [],
  constraint = '',
  sessionId = '',
  meal = 'dinner'
) {
  return apiFetch(
    '/suggest',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        ingredients,
        dislikes,
        constraint: constraint || null,
        meal,
        session_id: sessionId || undefined,
      }),
    },
    sessionId
  );
}

export function getIngredientsFromPhoto(imageFile, sessionId = '') {
  return apiFetch(
    '/ingredients-from-photo',
    {
      method: 'POST',
      body: buildImageFormData(imageFile, sessionId),
    },
    sessionId
  );
}

export function saveFromScreenshot(imageFile, sessionId = '') {
  return apiFetch(
    '/save-from-screenshot',
    {
      method: 'POST',
      body: buildImageFormData(imageFile, sessionId),
    },
    sessionId
  );
}

export function getPantry(sessionId = '') {
  return apiFetch(`/pantry${buildSessionQuery(sessionId)}`, { method: 'GET' }, sessionId);
}

export function savePantry(sessionId = '', ingredients = [], dislikes = []) {
  return apiFetch(
    '/pantry',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        session_id: sessionId || undefined,
        ingredients,
        dislikes,
      }),
    },
    sessionId
  );
}

export function getRecipeBox(sessionId = '') {
  return apiFetch(`/recipe-box${buildSessionQuery(sessionId)}`, { method: 'GET' }, sessionId);
}

export function saveRecipe(recipe, sessionId = '') {
  return apiFetch(
    '/recipe-box',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        session_id: sessionId || undefined,
        recipe,
      }),
    },
    sessionId
  );
}

export function deleteRecipe(recipeId, sessionId = '') {
  return apiFetch(
    `/recipe-box/${encodeURIComponent(recipeId)}${buildSessionQuery(sessionId)}`,
    { method: 'DELETE' },
    sessionId
  );
}

let sessionRequest = null;

export function getSession() {
  if (!sessionRequest) {
    sessionRequest = apiFetch('/session', { method: 'GET' }).catch((error) => {
      sessionRequest = null;
      throw error;
    });
  }
  return sessionRequest;
}

export function markEntered(sessionId = '') {
  return apiFetch('/session/enter', { method: 'POST' }, sessionId);
}

export async function checkHealth() {
  try {
    return await apiFetch('/health', { method: 'GET' });
  } catch (error) {
    console.warn('API Health Check failed:', error);
    return { status: 'down', error: error.message };
  }
}
