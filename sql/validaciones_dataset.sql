-- Migración posterior a las políticas RLS de la fase 5. Ejecutar con una cuenta administrativa.
-- Conserva versiones de anotaciones manuales. Cada retirada invalida la versión anterior.
BEGIN;

CREATE FUNCTION animalsense_privado.contexto_dataset(captura uuid)
RETURNS jsonb
LANGUAGE sql
STABLE
SET search_path = ''
AS $$
    SELECT COALESCE(jsonb_object_agg(e.id_evento::text, revision.id_revision), '{}'::jsonb)
    FROM public.eventos AS e
    LEFT JOIN LATERAL (
        SELECT r.id_revision
        FROM public.revisiones AS r
        WHERE r.id_evento = e.id_evento
        ORDER BY r.fecha_revision DESC, r.id_revision DESC
        LIMIT 1
    ) AS revision ON TRUE
    WHERE e.id_captura = captura
$$;

CREATE FUNCTION animalsense_privado.cajas_dataset(objetos jsonb, ancho integer, alto integer, contexto jsonb)
RETURNS boolean
LANGUAGE sql
IMMUTABLE STRICT
SET search_path = ''
AS $$
    SELECT CASE WHEN jsonb_typeof(objetos) <> 'array' THEN FALSE ELSE NOT EXISTS (
        SELECT 1
        FROM jsonb_array_elements(objetos) AS item(caja)
        WHERE CASE
            WHEN jsonb_typeof(caja) IS DISTINCT FROM 'object'
                OR COALESCE(caja ->> 'clase', '') NOT IN ('dog', 'cat')
                OR jsonb_typeof(caja -> 'x_min') IS DISTINCT FROM 'number'
                OR jsonb_typeof(caja -> 'y_min') IS DISTINCT FROM 'number'
                OR jsonb_typeof(caja -> 'x_max') IS DISTINCT FROM 'number'
                OR jsonb_typeof(caja -> 'y_max') IS DISTINCT FROM 'number'
                OR jsonb_typeof(caja -> 'eventos') IS DISTINCT FROM 'array' THEN TRUE
            ELSE NOT (
                (caja ->> 'x_min')::numeric BETWEEN 0 AND ancho - 1
                AND (caja ->> 'y_min')::numeric BETWEEN 0 AND alto - 1
                AND (caja ->> 'x_max')::numeric BETWEEN (caja ->> 'x_min')::numeric + 1 AND ancho
                AND (caja ->> 'y_max')::numeric BETWEEN (caja ->> 'y_min')::numeric + 1 AND alto
                AND trunc((caja ->> 'x_min')::numeric) = (caja ->> 'x_min')::numeric
                AND trunc((caja ->> 'y_min')::numeric) = (caja ->> 'y_min')::numeric
                AND trunc((caja ->> 'x_max')::numeric) = (caja ->> 'x_max')::numeric
                AND trunc((caja ->> 'y_max')::numeric) = (caja ->> 'y_max')::numeric
                AND NOT EXISTS (
                    SELECT 1 FROM jsonb_array_elements_text(caja -> 'eventos') AS enlace(id)
                    WHERE (contexto ->> enlace.id) IS NULL
                )
            )
        END
    ) END
$$;

REVOKE ALL ON FUNCTION animalsense_privado.contexto_dataset(uuid),
    animalsense_privado.cajas_dataset(jsonb, integer, integer, jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION animalsense_privado.contexto_dataset(uuid),
    animalsense_privado.cajas_dataset(jsonb, integer, integer, jsonb) TO authenticated;

CREATE TABLE public.validaciones_dataset (
    id_validacion uuid PRIMARY KEY,
    id_captura uuid NOT NULL REFERENCES public.capturas(id_captura),
    usuario_validador uuid NOT NULL REFERENCES auth.users(id),
    fecha_validacion timestamptz NOT NULL DEFAULT clock_timestamp(),
    estado text NOT NULL CHECK (estado IN ('validada', 'retirada')),
    ancho integer,
    alto integer,
    sha256_original text,
    negativa boolean NOT NULL,
    objetos jsonb NOT NULL CHECK (
        CASE WHEN jsonb_typeof(objetos) = 'array' THEN jsonb_array_length(objetos) <= 50 ELSE FALSE END
    ),
    contexto_revisiones jsonb NOT NULL CHECK (jsonb_typeof(contexto_revisiones) = 'object'),
    privacidad_revisada boolean NOT NULL,
    cobertura_completa boolean NOT NULL,
    CONSTRAINT validaciones_dataset_coherentes CHECK (
        CASE WHEN estado = 'retirada' THEN
            ancho IS NULL AND alto IS NULL AND sha256_original IS NULL
            AND NOT negativa AND objetos = '[]'::jsonb AND contexto_revisiones = '{}'::jsonb
            AND NOT privacidad_revisada AND NOT cobertura_completa
        ELSE
            ancho IS NOT NULL AND alto IS NOT NULL AND ancho > 0 AND alto > 0
            AND sha256_original IS NOT NULL AND sha256_original ~ '^[0-9a-f]{64}$'
            AND negativa = (objetos = '[]'::jsonb)
            AND privacidad_revisada AND cobertura_completa
            AND animalsense_privado.cajas_dataset(objetos, ancho, alto, contexto_revisiones)
        END
    )
);

CREATE INDEX validaciones_dataset_captura_fecha_idx ON public.validaciones_dataset
    (id_captura, fecha_validacion DESC, id_validacion DESC);

ALTER TABLE public.validaciones_dataset ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.validaciones_dataset FROM PUBLIC, anon, authenticated;
GRANT SELECT ON public.validaciones_dataset TO authenticated;
GRANT INSERT (id_validacion, id_captura, usuario_validador, estado, ancho, alto, sha256_original, negativa,
              objetos, contexto_revisiones, privacidad_revisada, cobertura_completa) ON public.validaciones_dataset TO authenticated;

CREATE POLICY dataset_leer_revisor ON public.validaciones_dataset
    FOR SELECT TO authenticated
    USING ((SELECT animalsense_privado.es_revisor_activo()));

CREATE POLICY dataset_insertar_revisor ON public.validaciones_dataset
    FOR INSERT TO authenticated
    WITH CHECK (
        (SELECT animalsense_privado.es_revisor_activo()) AND usuario_validador = (SELECT auth.uid())
        AND EXISTS (
            SELECT 1 FROM public.capturas AS c
            WHERE c.id_captura = validaciones_dataset.id_captura
                AND (
                    validaciones_dataset.estado = 'retirada'
                    OR (c.presencia_humana_detectada IS FALSE AND c.ruta_original IS NOT NULL
                        AND (c.ancho IS NULL OR c.ancho = validaciones_dataset.ancho)
                        AND (c.alto IS NULL OR c.alto = validaciones_dataset.alto))
                )
        )
        AND (
            estado = 'retirada'
            OR (
                contexto_revisiones = animalsense_privado.contexto_dataset(id_captura)
                AND EXISTS (SELECT 1 FROM jsonb_each(contexto_revisiones) AS revision
                            WHERE revision.value <> 'null'::jsonb)
            )
        )
    );

COMMIT;
