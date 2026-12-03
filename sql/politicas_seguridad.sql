-- Aplicar después de crear_tablas.sql desde una sesión administrativa.
BEGIN;

-- Una política previa podría ampliar los permisos al combinarse con estas.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_policies
        WHERE schemaname = 'public'
          AND tablename IN ('dispositivos', 'capturas', 'eventos', 'revisiones')
    ) THEN
        RAISE EXCEPTION 'Ya existen políticas en las tablas de AnimalSense AI. Revísalas antes de aplicar la migración.';
    END IF;
END;
$$;

-- Mantener este esquema fuera de los esquemas expuestos por la Data API.
CREATE SCHEMA animalsense_privado;
REVOKE ALL PRIVILEGES ON SCHEMA animalsense_privado FROM PUBLIC, anon, authenticated, service_role;

CREATE TABLE animalsense_privado.revisores_autorizados (
    usuario_id uuid PRIMARY KEY REFERENCES auth.users (id) ON DELETE CASCADE,
    activo boolean NOT NULL DEFAULT false,
    fecha_creacion timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE animalsense_privado.revisores_autorizados ENABLE ROW LEVEL SECURITY;
REVOKE ALL PRIVILEGES ON TABLE animalsense_privado.revisores_autorizados
    FROM PUBLIC, anon, authenticated, service_role;

-- La función solo comprueba la identidad de la sesión y devuelve un booleano.
CREATE FUNCTION animalsense_privado.es_revisor_activo()
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $$
    SELECT EXISTS (
        SELECT 1
        FROM animalsense_privado.revisores_autorizados AS revisor
        WHERE revisor.usuario_id = (SELECT auth.uid()) AND revisor.activo IS TRUE
    );
$$;

REVOKE ALL PRIVILEGES ON FUNCTION animalsense_privado.es_revisor_activo()
    FROM PUBLIC, anon, authenticated, service_role;
-- Las políticas enlazan la función por su nombre calificado al crearse.
GRANT EXECUTE ON FUNCTION animalsense_privado.es_revisor_activo() TO authenticated;

ALTER TABLE public.dispositivos ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.capturas ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.eventos ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.revisiones ENABLE ROW LEVEL SECURITY;

REVOKE ALL PRIVILEGES ON TABLE public.dispositivos, public.capturas, public.eventos, public.revisiones
    FROM PUBLIC, anon, authenticated;

GRANT SELECT ON TABLE public.dispositivos, public.capturas, public.eventos, public.revisiones TO authenticated;
GRANT INSERT ON TABLE public.capturas, public.eventos, public.revisiones TO authenticated;

-- En el MVP el revisor activo puede consultar todos los dispositivos y sus registros.
CREATE POLICY dispositivos_consultar ON public.dispositivos
    FOR SELECT TO authenticated
    USING (
        (SELECT animalsense_privado.es_revisor_activo())
        OR (activo IS TRUE AND usuario_autorizado = (SELECT auth.uid()))
    );

CREATE POLICY capturas_consultar ON public.capturas
    FOR SELECT TO authenticated
    USING (
        (SELECT animalsense_privado.es_revisor_activo())
        OR EXISTS (
            SELECT 1 FROM public.dispositivos AS dispositivo
            WHERE dispositivo.id_dispositivo = capturas.id_dispositivo
              AND dispositivo.activo IS TRUE
              AND dispositivo.usuario_autorizado = (SELECT auth.uid())
        )
    );

CREATE POLICY eventos_consultar ON public.eventos
    FOR SELECT TO authenticated
    USING (
        (SELECT animalsense_privado.es_revisor_activo())
        OR EXISTS (
            SELECT 1 FROM public.dispositivos AS dispositivo
            WHERE dispositivo.id_dispositivo = eventos.id_dispositivo
              AND dispositivo.activo IS TRUE
              AND dispositivo.usuario_autorizado = (SELECT auth.uid())
        )
    );

-- Si una cuenta aparece en ambos registros, prevalece el rol de revisor activo.
-- Para reintentos, conservar el UUID original y usar ON CONFLICT DO NOTHING.
CREATE POLICY capturas_insertar_del_dispositivo ON public.capturas
    FOR INSERT TO authenticated
    WITH CHECK (
        NOT (SELECT animalsense_privado.es_revisor_activo())
        AND EXISTS (
            SELECT 1 FROM public.dispositivos AS dispositivo
            WHERE dispositivo.id_dispositivo = capturas.id_dispositivo
              AND dispositivo.activo IS TRUE
              AND dispositivo.usuario_autorizado = (SELECT auth.uid())
        )
    );

CREATE POLICY eventos_insertar_del_dispositivo ON public.eventos
    FOR INSERT TO authenticated
    WITH CHECK (
        NOT (SELECT animalsense_privado.es_revisor_activo())
        AND EXISTS (
            SELECT 1 FROM public.dispositivos AS dispositivo
            WHERE dispositivo.id_dispositivo = eventos.id_dispositivo
              AND dispositivo.activo IS TRUE
              AND dispositivo.usuario_autorizado = (SELECT auth.uid())
        )
    );

CREATE POLICY revisiones_consultar ON public.revisiones
    FOR SELECT TO authenticated
    USING ((SELECT animalsense_privado.es_revisor_activo()));

-- La FK de revisiones.id_evento exige que el evento exista.
CREATE POLICY revisiones_insertar_propias ON public.revisiones
    FOR INSERT TO authenticated
    WITH CHECK (
        (SELECT animalsense_privado.es_revisor_activo())
        AND usuario_revisor = (SELECT auth.uid())
    );

COMMIT;
