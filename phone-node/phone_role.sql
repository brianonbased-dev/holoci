-- The phone watcher's whole reach into the mesh store: two functions.
--
-- Running this on a live store is an OPERATOR ACT. It creates a role
-- that cannot log in. Issuing its login is a separate custody act, and
-- no credential belongs in this file.
--
-- Who is calling is read from the login itself (session_user looked up in
-- watcher_logins), never from what the caller says. nodes.store_role is
-- left free: the checker stage gets its own, wider login under the same
-- enrollment, and neither login changes the other. The role gets no
-- table grant and joins no tenant group, so a stolen phone login cannot
-- promote itself, touch another node, read the mesh or take a lease.

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'phone_watcher_1') THEN
    CREATE ROLE phone_watcher_1 NOLOGIN NOINHERIT CONNECTION LIMIT 3;
  END IF;
END $$;
ALTER ROLE phone_watcher_1 SET statement_timeout = '15s';

-- One row per watcher login, written by the operator at enrollment.
-- Nobody else is granted anything on it.
CREATE TABLE IF NOT EXISTS public.watcher_logins (
  role_name   text PRIMARY KEY,
  node_id     text NOT NULL REFERENCES public.nodes(node_id),
  ring_target text NOT NULL
);
REVOKE ALL ON public.watcher_logins FROM PUBLIC;

CREATE OR REPLACE FUNCTION public.phone_heartbeat() RETURNS timestamptz
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE n int;
BEGIN
  UPDATE public.nodes n SET last_seen = clock_timestamp()
    FROM public.watcher_logins l
   WHERE l.role_name = session_user AND n.node_id = l.node_id
     AND n.status IN ('advisory', 'trusted');
  GET DIAGNOSTICS n = ROW_COUNT;
  IF n <> 1 THEN RAISE EXCEPTION 'this login is not one active node'; END IF;
  RETURN clock_timestamp();
END $$;

-- started: what phone_heartbeat() returned when the round began.
CREATE OR REPLACE FUNCTION public.phone_file_report(
  kind text, started timestamptz, payload jsonb) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_variable
DECLARE
  me public.watcher_logins%ROWTYPE;
  new_id bigint;
  held interval := clock_timestamp() - started;
BEGIN
  -- the row lock also makes the spacing rule below hold under races
  SELECT l.* INTO me FROM public.watcher_logins l
    JOIN public.nodes n ON n.node_id = l.node_id
   WHERE l.role_name = session_user AND n.status IN ('advisory', 'trusted')
   FOR UPDATE OF n;
  IF NOT FOUND THEN RAISE EXCEPTION 'this login is not an active node'; END IF;

  IF kind IS NULL OR kind NOT IN ('baby_report', 'baby_crosscheck') THEN
    RAISE EXCEPTION 'event kind not allowed';
  END IF;
  IF held IS NULL OR held < interval '0' OR held > interval '120 seconds' THEN
    RAISE EXCEPTION 'round is too old to file';
  END IF;
  IF payload IS NULL OR octet_length(payload::text) > 8192
     OR jsonb_typeof(payload) <> 'object' THEN
    RAISE EXCEPTION 'payload refused';
  END IF;
  IF jsonb_typeof(payload->'all_ok') IS DISTINCT FROM 'boolean'
     OR jsonb_typeof(payload->'checks') IS DISTINCT FROM 'array'
     OR (payload - ARRAY['checks', 'all_ok', 'target_project']) <> '{}'::jsonb THEN
    RAISE EXCEPTION 'payload refused';
  END IF;
  IF EXISTS (SELECT 1 FROM jsonb_array_elements(payload->'checks') c
              WHERE jsonb_typeof(c) <> 'object') THEN
    RAISE EXCEPTION 'payload refused';
  END IF;
  IF EXISTS (SELECT 1 FROM jsonb_array_elements(payload->'checks') c
              WHERE (c - ARRAY['surface', 'kind', 'reach', 'ok', 'status',
                               'ms', 'error']) <> '{}'::jsonb) THEN
    RAISE EXCEPTION 'payload refused';
  END IF;
  -- it may speak only about the project it was enrolled to watch
  IF (payload->>'target_project') IS DISTINCT FROM
     (CASE WHEN kind = 'baby_crosscheck'
           THEN me.ring_target END)
     OR (kind = 'baby_crosscheck' AND payload->>'target_project' IS NULL) THEN
    RAISE EXCEPTION 'target project not allowed';
  END IF;
  IF EXISTS (SELECT 1 FROM public.events e
              WHERE e.node_id = me.node_id AND e.kind = kind
                AND e.at > clock_timestamp() - interval '60 seconds') THEN
    RAISE EXCEPTION 'too soon after the last one';
  END IF;

  INSERT INTO public.events(kind, node_id, payload)
  VALUES (kind, me.node_id,
          payload || jsonb_build_object('node', me.node_id, 'self', '{}'::jsonb))
  RETURNING id INTO new_id;
  RETURN new_id;
END $$;

REVOKE ALL ON FUNCTION public.phone_heartbeat() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.phone_file_report(text, timestamptz, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.phone_heartbeat() TO phone_watcher_1;
GRANT EXECUTE ON FUNCTION public.phone_file_report(text, timestamptz, jsonb)
  TO phone_watcher_1;
