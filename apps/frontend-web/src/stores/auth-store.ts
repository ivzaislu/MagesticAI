/**
 * Authentication store for web UI
 */

import { create } from 'zustand';
import { persist } from 'zustand/middleware';
import { getAuthToken, setAuthToken, clearAuthToken } from '../lib/auth';
import { wsManager } from '../lib/websocket';

interface AuthState {
  isAuthenticated: boolean;
  isLoading: boolean;
  error: string | null;

  // Actions
  login: (token: string) => Promise<boolean>;
  logout: () => void;
  checkAuth: () => Promise<boolean>;
}

export const useAuthStore = create<AuthState>()(
  persist(
    (set, get) => ({
      isAuthenticated: false,
      isLoading: false,
      error: null,

      login: async (token: string) => {
        set({ isLoading: true, error: null });

        try {
          // Validate token against a protected endpoint. /api/health is
          // public and answers 200 for ANY string, which let wrong tokens
          // through the login screen; /api/settings (same as checkAuth)
          // rejects them with 401 immediately.
          const response = await fetch('/api/settings', {
            headers: {
              Authorization: `Bearer ${token}`,
            },
          });

          if (response.ok) {
            setAuthToken(token);
            // Re-establish the global events WebSocket with the new token:
            // it may have been rejected (4001) before login succeeded.
            wsManager.reconnect('/ws/events');
            set({ isAuthenticated: true, isLoading: false });
            return true;
          } else {
            set({ error: 'Invalid token', isLoading: false });
            return false;
          }
        } catch (error) {
          set({
            error: error instanceof Error ? error.message : 'Login failed',
            isLoading: false,
          });
          return false;
        }
      },

      logout: () => {
        clearAuthToken();
        set({ isAuthenticated: false, error: null });
      },

      checkAuth: async () => {
        const token = getAuthToken();

        set({ isLoading: true });

        try {
          // Probe a protected endpoint. When no token is stored, call
          // without Authorization: the backend may run in "no-auth" mode
          // (DISABLE_AUTH) or trust loopback connections
          // (TRUST_LOCALHOST, e.g. local Windows installs) — in that case
          // the request succeeds and the login screen is skipped entirely.
          const response = await fetch(
            '/api/settings',
            token
              ? { headers: { Authorization: `Bearer ${token}` } }
              : undefined
          );

          if (response.ok) {
            set({ isAuthenticated: true, isLoading: false });
            return true;
          }

          // Token rejected — clear it
          if (response.status === 401 || response.status === 403) {
            clearAuthToken();
            set({ isAuthenticated: false, isLoading: false });
          } else {
            // Server error but token might still be valid - keep it
            set({ isAuthenticated: false, isLoading: false });
          }

          return false;
        } catch {
          // Network error - don't clear token, backend might just be starting up
          set({ isAuthenticated: false, isLoading: false });
          return false;
        }
      },
    }),
    {
      name: 'openmagic-ai-auth',
      partialize: (state) => ({
        // Don't persist isAuthenticated - always re-check on load
      }),
    }
  )
);
