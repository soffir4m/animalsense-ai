-- Aplicar después de las políticas de Database y con animal-captures ya creado.
-- El registro de revisores sigue en animalsense_privado, fuera de la Data API.
BEGIN;

DO $migracion$
DECLARE
    politica_conflictiva text;
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM storage.buckets AS bucket
        WHERE bucket.id = 'animal-captures'
          AND bucket.public IS FALSE
          AND bucket.file_size_limit IN (5000000, 5242880)
          AND bucket.allowed_mime_types = ARRAY['image/png']::text[]
          -- Las versiones de Storage sin esta columna carecen de versionado.
          AND COALESCE(to_jsonb(bucket) ->> 'versioning_status', 'DISABLED') = 'DISABLED'
    ) THEN
        RAISE EXCEPTION 'Se requiere el bucket animal-captures privado, con límite de 5 MB, solo image/png y sin versionado.';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_class
        WHERE oid = 'storage.objects'::regclass AND relrowsecurity
    ) THEN
        RAISE EXCEPTION 'Se requiere RLS habilitado en storage.objects.';
    END IF;

    -- Las políticas permisivas se combinan con OR. Examinar USING y WITH CHECK
    -- para detectar también políticas que permitan mover objetos entre buckets.
    -- Una igualdad directa a otro bucket demuestra aislamiento. Si un filtro
    -- más complejo no permite comprobarlo aquí, pedir revisión administrativa.
    SELECT politica.policyname::text INTO politica_conflictiva
    FROM pg_catalog.pg_policies AS politica
    WHERE politica.schemaname = 'storage'
      AND politica.tablename = 'objects'
      AND politica.permissive = 'PERMISSIVE'
      AND EXISTS (
          SELECT 1
          FROM (VALUES
              (CASE WHEN politica.cmd <> 'INSERT' THEN COALESCE(politica.qual, 'true') END),
              (CASE WHEN politica.cmd IN ('INSERT', 'UPDATE', 'ALL')
                    THEN COALESCE(politica.with_check, politica.qual, 'true') END)
          ) AS expresion(filtro)
          WHERE expresion.filtro IS NOT NULL
            AND expresion.filtro <> 'false'
            AND (
                expresion.filtro COLLATE "C" !~ $ruta$^\(bucket_id = '[A-Za-z0-9_-]+'::text\)$$ruta$
                OR expresion.filtro = $filtro$(bucket_id = 'animal-captures'::text)$filtro$
            )
      )
    ORDER BY politica.policyname
    LIMIT 1;

    IF FOUND THEN
        RAISE EXCEPTION 'Revisa la política % de storage.objects. Puede ampliar el acceso a animal-captures.', politica_conflictiva;
    END IF;
END;
$migracion$;

-- Lectura autenticada, incluido el listado y la consulta de metadatos.
-- El revisor puede leer evidencias de cualquier dispositivo registrado.
CREATE POLICY animalsense_capturas_storage_leer ON storage.objects
    FOR SELECT TO authenticated
    USING (
        bucket_id = 'animal-captures'
        AND name COLLATE "C" ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,63}/[0-9a-f]{32}/(original|anotada)[.]png$'
        AND (SELECT storage.allow_any_operation(ARRAY[
            'object.list', 'object.list_v2', 'object.get_authenticated',
            'object.get_authenticated_info', 'object.head_authenticated_info'
        ]))
        AND EXISTS (
            SELECT 1 FROM public.dispositivos AS dispositivo
            WHERE dispositivo.id_dispositivo = split_part(objects.name, '/', 1)
              AND (
                  (SELECT animalsense_privado.es_revisor_activo())
                  OR (dispositivo.activo IS TRUE AND dispositivo.usuario_autorizado = (SELECT auth.uid()))
              )
        )
    );

-- Solo carga estándar sin sobrescritura. El revisor activo conserva precedencia.
-- No consultar public.capturas aquí. Su registro se inserta después de la carga.
CREATE POLICY animalsense_capturas_storage_subir ON storage.objects
    FOR INSERT TO authenticated
    WITH CHECK (
        bucket_id = 'animal-captures'
        AND name COLLATE "C" ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,63}/[0-9a-f]{32}/(original|anotada)[.]png$'
        AND (SELECT storage.allow_only_operation('object.upload'))
        AND NOT (SELECT animalsense_privado.es_revisor_activo())
        AND EXISTS (
            SELECT 1 FROM public.dispositivos AS dispositivo
            WHERE dispositivo.id_dispositivo = split_part(objects.name, '/', 1)
              AND dispositivo.activo IS TRUE
              AND dispositivo.usuario_autorizado = (SELECT auth.uid())
        )
    );

-- El cliente comprobará la privacidad antes de subir y rechazará evaluaciones
-- positivas, indeterminadas o contradictorias. RLS no analiza los píxeles.
-- Guardar las claves originales, cargar con upsert desactivado y luego registrar
-- las referencias en PostgreSQL. Si ese registro falla, mantener el envío como
-- pendiente. Ante una clave existente, descargar y comparar el hash SHA-256 antes
-- de reintentar el registro. Un contenido distinto es un conflicto, no un éxito.
-- Los huérfanos que no se puedan conciliar se revisarán de forma administrativa
-- por la API de Storage. El dispositivo no recibe permiso de eliminación.
COMMIT;
