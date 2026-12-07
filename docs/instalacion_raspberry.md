# Instalación de AnimalSense AI en Raspberry Pi

El entorno verificado es Raspberry Pi 4 con Raspberry Pi OS de 64 bits, arquitectura
`aarch64` y Python 3.13.5. En Windows se conserva el entorno actual de Python 3.12.10
y se sigue usando `requirements.txt` para YOLO26n en formato PyTorch.

## 1. Preparar un entorno nuevo

Desde la raíz del repositorio en la Raspberry Pi, comprueba que `uname -m` devuelve
`aarch64` y que el intérprete es el esperado. Si ya tienes un `.venv` operativo,
puedes activarlo y pasar directamente a las comprobaciones del paso 4.

```bash
uname -m
python3 --version
python3 -m venv .venv
source .venv/bin/activate
python --version
```

## 2. Instalar PyTorch y TorchVision para CPU

En el entorno nuevo, instala estas dos versiones primero, desde el índice oficial
para CPU. `--only-binary=:all:` exige paquetes binarios compatibles.

```bash
python -m pip install --only-binary=:all: \
  --index-url https://download.pytorch.org/whl/cpu \
  "torch==2.15.0+cpu" "torchvision==0.29.2+cpu"
```

Si ese paso falla, detén la instalación y comprueba la versión de Python, la
arquitectura y el índice. El sufijo `+cpu` forma parte de ambas versiones exactas.

## 3. Instalar las dependencias del proyecto

```bash
python -m pip install -r requirements-raspberry.txt
```

El archivo incorpora `requirements.txt`, que ya fija Ultralytics en `8.4.219`.
En Linux ARM64 añade NCNN `1.0.20261020`, Portalocker `4.4.2` y Tqdm `4.70.1`.
Portalocker y Tqdm se declaran explícitamente porque faltaron en la instalación
verificada. Las dos versiones exactas `+cpu` mantienen los binarios del paso 2
durante la resolución. Si otra dependencia exige una versión incompatible, pip
reportará un conflicto.

Mantén las dos instalaciones separadas. Al combinar índices con
`--extra-index-url`, pip evalúa los candidatos de todos los índices sin asignarles
prioridad. Consulta la [documentación de pip sobre búsqueda de paquetes](https://pip.pypa.io/en/stable/cli/pip_install/#finding-packages).

## 4. Verificar dependencias e importaciones

```bash
python -m pip check
YOLO_AUTOINSTALL=false python - <<'PY'
from importlib import import_module
from importlib.metadata import version

modulos = {
    "ultralytics": "ultralytics",
    "torch": "torch",
    "torchvision": "torchvision",
    "ncnn": "ncnn",
    "portalocker": "portalocker",
    "tqdm": "tqdm",
    "opencv-python": "cv2",
    "numpy": "numpy",
    "pandas": "pandas",
    "PyYAML": "yaml",
    "python-dotenv": "dotenv",
    "supabase": "supabase",
    "streamlit": "streamlit",
}
for paquete, modulo in modulos.items():
    import_module(modulo)
    print(f"{paquete}=={version(paquete)}")

assert version("torch") == "2.15.0+cpu"
assert version("torchvision") == "0.29.2+cpu"
PY
```

Se espera que `pip check` indique `No broken requirements found.`. Quedan por
registrar las versiones de Raspberry de OpenCV, NumPy, Pandas, PyYAML,
python-dotenv, Supabase y Streamlit, además de sus dependencias transitivas.
Hasta registrarlas, esta guía reproduce las versiones verificadas del modelo
y del entorno de inferencia que están fijadas, y pip resuelve el resto.

## 5. Exportar a NCNN solo cuando haga falta

Si ya tienes el directorio `yolo26n_ncnn_model/`, puedes usarlo sin PNNX.
Instala PNNX `20260526` únicamente en el entorno donde vayas a exportar.
Para el siguiente comando de exportación, usa los pesos locales `yolo26n.pt`
y una ubicación donde todavía no exista `yolo26n_ncnn_model/`.
Ultralytics escribe en ese mismo directorio al repetir una exportación.
Consulta la [guía de exportación NCNN de Ultralytics](https://docs.ultralytics.com/integrations/ncnn/).

```bash
python -m pip install -r requirements-raspberry.txt "pnnx==20260526"
python -m pip check
python -c 'from importlib.metadata import version; assert version("pnnx") == "20260526"'
if [ -f yolo26n.pt ] && [ ! -e yolo26n_ncnn_model ]; then
    YOLO_AUTOINSTALL=false yolo export model=./yolo26n.pt format=ncnn imgsz=640 quantize=32 device=cpu
else
    printf '%s\n' 'Se requieren los pesos locales y un directorio de salida nuevo.' >&2
fi
```

El resultado es un modelo NCNN FP32 a 640 píxeles. Conserva juntos
`model.ncnn.param`, `model.ncnn.bin` y `metadata.yaml` en el directorio
`*_ncnn_model/`, que Git excluye. La ruta predeterminada del
[perfil de Raspberry Pi](../config/config.raspberry.yaml) es
`yolo26n_ncnn_model/`, relativa a la raíz del repositorio. Selecciona ese
perfil con `--config config/config.raspberry.yaml`. Las pruebas con este
formato están descritas en la [validación multiplataforma](validacion_multiplataforma.md).
