import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import type { PropsWithChildren } from "react";

import type { Session } from "../api/generated";
import { ApiFailure, beginAuthenticationGeneration, sessionApi, subscribeAuthenticationFailure } from "../api/client";
import type { LoginInput } from "../api/client";

type SessionStatus = "checking" | "anonymous" | "authenticated" | "unavailable";

type SessionContextValue = {
  status: SessionStatus;
  session: Session | null;
  login(input: LoginInput): Promise<void>;
  logout(): Promise<void>;
  requireAuthentication(requestGeneration: number): void;
  currentAuthenticationGeneration(): number;
  refresh(): Promise<void>;
};

const SessionContext = createContext<SessionContextValue | null>(null);

export function SessionProvider({ children }: PropsWithChildren) {
  const [status, setStatus] = useState<SessionStatus>("checking");
  const [session, setSession] = useState<Session | null>(null);
  const authenticationEpoch = useRef(0);

  const advanceAuthenticationEpoch = useCallback(() => {
    const next = beginAuthenticationGeneration();
    authenticationEpoch.current = next;
    return next;
  }, []);

  const clear = useCallback(() => {
    advanceAuthenticationEpoch();
    setSession(null);
    setStatus("anonymous");
  }, [advanceAuthenticationEpoch]);

  const clearForRequest = useCallback((requestGeneration: number) => {
    if (authenticationEpoch.current === requestGeneration) clear();
  }, [clear]);

  const refresh = useCallback(async () => {
    const requestEpoch = advanceAuthenticationEpoch();
    setStatus("checking");
    try {
      const current = await sessionApi.current();
      if (authenticationEpoch.current !== requestEpoch) return;
      setSession(current);
      setStatus("authenticated");
    } catch (error) {
      if (authenticationEpoch.current !== requestEpoch) return;
      if (error instanceof ApiFailure && (error.code === "SESSION_REQUIRED" || error.code === "SESSION_EXPIRED")) {
        clear();
      } else {
        setSession(null);
        setStatus("unavailable");
      }
    }
  }, [advanceAuthenticationEpoch, clear]);

  useEffect(() => {
    let active = true;
    const requestEpoch = advanceAuthenticationEpoch();
    sessionApi.current().then(
      (current) => {
        if (!active || authenticationEpoch.current !== requestEpoch) return;
        setSession(current);
        setStatus("authenticated");
      },
      (error: unknown) => {
        if (!active || authenticationEpoch.current !== requestEpoch) return;
        if (error instanceof ApiFailure && (error.code === "SESSION_REQUIRED" || error.code === "SESSION_EXPIRED")) {
          clear();
          return;
        }
        setSession(null);
        setStatus("unavailable");
      },
    );
    return () => {
      active = false;
    };
  }, [clear]);

  const login = useCallback(async (input: LoginInput) => {
    const requestEpoch = advanceAuthenticationEpoch();
    const established = await sessionApi.login(input);
    if (authenticationEpoch.current !== requestEpoch) return;
    setSession(established);
    setStatus("authenticated");
  }, [advanceAuthenticationEpoch]);

  const logout = useCallback(async () => {
    const requestEpoch = advanceAuthenticationEpoch();
    const token = session?.csrf_token;
    await sessionApi.logout(token);
    if (authenticationEpoch.current === requestEpoch) clear();
  }, [advanceAuthenticationEpoch, clear, session]);

  useEffect(() => subscribeAuthenticationFailure(clearForRequest), [clearForRequest]);

  const value = useMemo<SessionContextValue>(
    () => ({
      status,
      session,
      login,
      logout,
      requireAuthentication: clearForRequest,
      currentAuthenticationGeneration: () => authenticationEpoch.current!,
      refresh,
    }),
    [clearForRequest, login, logout, refresh, session, status],
  );
  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export function useSession(): SessionContextValue {
  const value = useContext(SessionContext);
  if (!value) throw new Error("useSession must be used inside SessionProvider");
  return value;
}
