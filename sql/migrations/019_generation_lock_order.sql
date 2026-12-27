-- Take the alert row before the per-alert generation lock in stage_generation()
-- and project(). 008 took the generation lock first in both. A host that locks
-- the alert row before it stages (alrust's acknowledgement transaction) then
-- takes the two locks in the reverse order of a concurrent projection, and the
-- two can deadlock. With the row first everywhere they queue on the row.
-- Only the order of the lock statements and their comments change; every check,
-- write, grant and result is the same. Schema stays 5; old migrations remain
-- immutable and explicit reseal is required.
DO $$
DECLARE installed integer;
BEGIN
 SELECT schema_version INTO STRICT installed FROM zabalack.installation WHERE singleton;
 IF installed<>5 THEN
  RAISE EXCEPTION '019 requires schema 5; found schema %',installed;
 END IF;
END $$;

-- Do not bless existing routine drift or compare a stale pre-upgrade seal, for
-- the reason 009 to 014 give: only the first migration of a pass may
-- compare against the seal 13_reseal.sql replaces afterwards.
DO $$
DECLARE recorded text; live jsonb;
BEGIN
 live:=zabalack.catalog_fingerprints();
 SELECT routine_bodies_md5 INTO recorded FROM zabalack.installation WHERE singleton;
 IF recorded IS NULL OR recorded<>live->>'routines' THEN
  RAISE EXCEPTION 'routine body drift before 019; restore the shipped routines before migrating';
 END IF;
END $$;

CREATE OR REPLACE FUNCTION zabalack.stage_generation(p_alert text, p_action uuid, p_intent jsonb) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,zabalack SET timezone='UTC' AS $$
DECLARE s bigint; row_customer text;
BEGIN
 IF p_alert IS NULL OR length(p_alert) NOT BETWEEN 1 AND 128 OR p_action IS NULL THEN
  RAISE EXCEPTION 'staging identity required';
 END IF;
 IF jsonb_typeof(p_intent) IS DISTINCT FROM 'object' OR octet_length(p_intent::text)>16384
   OR p_intent->>'action_id' IS DISTINCT FROM p_action::text OR p_intent->>'alert_id' IS DISTINCT FROM p_alert THEN
  RAISE EXCEPTION 'staged intent does not bind to this staging';
 END IF;
 SELECT customer INTO row_customer FROM public.alerts WHERE id=p_alert FOR UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION 'staging target missing'; END IF;
 -- The alert row, then the generation lock (019): a caller that already holds
 -- the row, as alrust does before it stages, takes them in the same order as
 -- project(), so the two queue on the row and cannot deadlock.
 PERFORM pg_advisory_xact_lock(hashtextextended('zabalack.generation:'||p_alert,0));
 IF p_intent->>'customer' IS DISTINCT FROM row_customer THEN
  RAISE EXCEPTION 'staged intent does not bind to the alert customer';
 END IF;
 -- The signer issues a fresh action_id per staging, so an existing one is a
 -- replay of something already recorded: refuse rather than re-stage it.
 INSERT INTO zabalack.alert_generations(alert_id,action_id,recorded_by) VALUES(p_alert,p_action,'staging')
  ON CONFLICT(action_id) DO NOTHING RETURNING seq INTO s;
 IF s IS NULL THEN RAISE EXCEPTION 'generation already recorded'; END IF;
 UPDATE public.alerts SET attributes=(coalesce(attributes,'{}'::jsonb)-'zabbix_ack_sync_local_at')
  ||jsonb_build_object('zabbix_ack_sync','pending','zabbix_ack_sync_reason','awaiting_capture',
   'zabbix_ack_sync_action_id',p_action::text,'zabbix_ack_sync_intent',p_intent)
  WHERE id=p_alert;
 INSERT INTO zabalack.audit(operation,actor_ref,object_ref,details)
  VALUES('stage_generation',session_user,p_alert,jsonb_build_object('action_id',p_action,'seq',s));
 RETURN s;
END $$;
REVOKE ALL ON FUNCTION zabalack.stage_generation(text,uuid,jsonb) FROM PUBLIC;
-- CREATE OR REPLACE keeps the existing EXECUTE grant to the application role
-- (sql/install/12_application_grant.sql); a migration cannot know that role.

CREATE OR REPLACE FUNCTION zabalack.project(p_action uuid) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,zabalack SET timezone='UTC' AS $$
DECLARE a zabalack.actions; attrs jsonb; target_customer text; why text; display_state text; local_at timestamptz;
 alert_present boolean; newest uuid;
BEGIN
 SELECT * INTO STRICT a FROM zabalack.actions WHERE action_id=p_action FOR UPDATE;
 -- UPDATE(column) does not give SELECT(other columns); this list matches explicit grants.
 SELECT attributes,customer INTO attrs,target_customer FROM public.alerts WHERE id=a.alert_id FOR UPDATE;
 alert_present:=FOUND;
 -- The alert row, then the generation lock: the order stage_generation() takes
 -- them since 019, also when its caller already holds the row, so a staging and
 -- a projection of one alert serialise rather than deadlock.
 PERFORM pg_advisory_xact_lock(hashtextextended('zabalack.generation:'||a.alert_id,0));
 newest:=zabalack.newest_generation(a.alert_id);
 IF attrs->>'zabbix_ack_sync_local_at' IS NOT NULL THEN
  -- API-writable: any value the cast rejects refuses, as 002 refused the
  -- malformed formats it named, rather than raising out of the projection.
  BEGIN local_at:=(attrs->>'zabbix_ack_sync_local_at')::timestamptz;
  EXCEPTION WHEN OTHERS THEN local_at:='infinity'::timestamptz; END;
 END IF;
 IF NOT alert_present THEN why := 'projection_target_missing';
 ELSIF local_at>a.issued_at THEN why := 'projection_local_generation_mismatch';
 ELSIF target_customer IS DISTINCT FROM a.customer THEN why := 'projection_customer_mismatch';
 ELSIF attrs->>'zabbix_instance' IS DISTINCT FROM a.instance OR attrs->>'zabbix_event_id' IS DISTINCT FROM a.event_id
  OR attrs->>'zabbix_trigger_id' IS DISTINCT FROM a.trigger_id THEN why := 'projection_source_generation_mismatch';
 -- 002's capture_order comparison is not kept: the fence is the one ordering.
 -- Every action row follows a capture whose intent validated, and that capture
 -- (or the backfill) recorded its generation, so the fence sees everything
 -- capture_order saw; and under two concurrent acknowledgements the two orders
 -- can disagree — B staged after A but captured first — and refuse both forever.
 ELSIF newest IS NULL THEN
  -- No generation recorded anywhere. Migration records one for every alert
  -- with an action row or a staged intent, so this is a row whose generation
  -- evidence never existed; refuse rather than let an arbitrarily old
  -- projection through.
  why := 'projection_generation_unknown';
 ELSIF newest<>a.action_id THEN why := 'projection_action_generation_mismatch';
 ELSE
  display_state := CASE WHEN a.state IN ('ok','failed','expired','skipped') THEN a.state ELSE 'pending' END;
  -- Caller cannot supply a patch; every value is derived from the authoritative row.
  UPDATE public.alerts SET attributes=(coalesce(attributes,'{}'::jsonb)-'zabbix_ack_sync_intent')||jsonb_build_object(
   'zabbix_ack_sync',display_state,'zabbix_ack_sync_reason',coalesce(a.reason,a.state),
   'zabbix_ack_sync_action_id',a.action_id::text,'zabbix_ack_sync_generation',a.capture_order,
   'zabbix_ack_sync_effect_id',a.effect_id::text) WHERE id=a.alert_id;
  why := 'projected';
 END IF;
 UPDATE zabalack.actions SET projection_at=clock_timestamp(),projection_reason=why,projection_due_at=NULL WHERE action_id=p_action;
 INSERT INTO zabalack.audit(operation,actor_ref,object_ref,details) VALUES('projection',session_user,p_action::text,jsonb_build_object('result',why));
 RETURN jsonb_build_object('action_id',p_action,'reason',why);
END $$;
REVOKE ALL ON FUNCTION zabalack.project(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION zabalack.project(uuid) TO zabalack_worker;

-- Re-recorded here, for the same reason 008 records it: capture_health() and
-- 13_reseal.sql compare the live routine digest against this column, no seal
-- writes it, and this file has just replaced two routine bodies. The schema
-- version stays 5: this migration ships no new structure and the worker pins 5.
UPDATE zabalack.installation
 SET routine_bodies_md5=(SELECT zabalack.catalog_fingerprints()->>'routines')
 WHERE singleton;
