import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router";

import { api } from "../api";
import { Back, Title } from "../ui";

/** Fyers sends the browser here after its login page. */
export function FyersReturn() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const sent = useRef(false);
  const [reply] = useState(() => new URLSearchParams(window.location.search));
  const code = reply.get("auth_code");
  const state = reply.get("state");
  const complete = useMutation({
    mutationFn: api.completeFyersLogin,
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["fyers"] });
      void navigate("/market-data", { replace: true });
    },
  });
  const { mutate } = complete;

  useEffect(() => {
    // The code works once, so never send it twice or leave it in the address bar.
    if (sent.current || !code || !state) return;
    sent.current = true;
    window.history.replaceState(null, "", "/fyers");
    mutate({ auth_code: code, state });
  }, [code, state, mutate]);

  if (code && state && !complete.isError) return <p className="muted">Connecting to Fyers…</p>;
  return (
    <>
      <Title>Fyers is not connected</Title>
      <p className="notice bad">
        {complete.error?.message ?? reply.get("message") ?? "Fyers did not complete the login."}
      </p>
      <Back to="/market-data">Go back and try again</Back>
    </>
  );
}
