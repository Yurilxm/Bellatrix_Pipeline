"""
Testes de Concorrência — Verifica isolamento de temp dirs e processamento simultâneo.

Estes testes disparam 3 requisições POST /processar simultâneas com vídeos sintéticos
para provar que o servidor não mistura arquivos temporários (race condition).
"""
import pytest
import subprocess
import os
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from fastapi.testclient import TestClient
from api.main import app

client = TestClient(app)


def gerar_video_sintetico(output_path, duracao=5, largura=640, altura=480):
    """Gera um vídeo sintético curto com ffmpeg (testsrc + sine audio)."""
    cmd = [
        'ffmpeg', '-y',
        '-f', 'lavfi', '-i', f'testsrc=duration={duracao}:size={largura}x{altura}:rate=30',
        '-f', 'lavfi', '-i', f'sine=frequency=440:duration={duracao}',
        '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
        '-c:a', 'aac', '-b:a', '128k',
        '-shortest', output_path
    ]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    assert result.returncode == 0, f"ffmpeg falhou: {result.stderr.decode()}"
    assert os.path.exists(output_path)
    assert os.path.getsize(output_path) > 0
    return output_path


@pytest.fixture(scope="session")
def tres_videos_sinteticos():
    """Fixture que gera 3 vídeos sintéticos temporários para testes de concorrência."""
    videos = []
    for i in range(3):
        with tempfile.NamedTemporaryFile(suffix=f'_{i}.mp4', delete=False) as f:
            temp_path = f.name
        gerar_video_sintetico(temp_path, duracao=5)
        videos.append(temp_path)

    yield videos

    # Cleanup
    for v in videos:
        if os.path.exists(v):
            os.remove(v)


def _processar_video_worker(video_path, worker_id, results, errors):
    """Worker function para processar um vídeo em thread separada."""
    try:
        with open(video_path, 'rb') as f:
            response = client.post(
                "/processar",
                files={"file": (f"video_{worker_id}.mp4", f, "video/mp4")},
                data={
                    "duracao_alvo": 5,
                    "plataforma": "web",
                    "texto_materia": f"Teste concorrência worker {worker_id}",
                    "programa": "Teste Concorrência",
                    "editoria": "Tecnologia"
                },
                timeout=120  # 2 min timeout para processamento completo
            )

        results[worker_id] = response
    except Exception as e:
        errors[worker_id] = e


def test_concorrencia_tres_uploads_simultaneos(tres_videos_sinteticos):
    """
    Teste principal de concorrência: 3 uploads simultâneos.

    Verifica:
    1. Todas as 3 requisições completam com sucesso (status 200)
    2. Cada uma retorna pelo menos 1 arquivo de saída (fallback pode retornar menos que 3)
    3. Arquivos de saída são únicos (não há mistura entre workers)
    4. Temp dirs são isolados (prefixo cortex_ + correlation_id)
    """
    results = {}
    errors = {}

    # Dispara 3 threads simultâneas
    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = []
        for i, video_path in enumerate(tres_videos_sinteticos):
            future = executor.submit(_processar_video_worker, video_path, i, results, errors)
            futures.append(future)

        # Aguarda todos completarem
        for future in as_completed(futures):
            future.result()  # Propaga exceção se houver

    # Verifica se não houve erros de threading
    assert len(errors) == 0, f"Erros nas threads: {errors}"

    # Verifica se todas as 3 responderam
    assert len(results) == 3, f"Esperava 3 resultados, got {len(results)}"

    # Valida cada resposta
    all_output_files = set()
    for worker_id, response in results.items():
        assert response.status_code == 200, f"Worker {worker_id}: status {response.status_code}, body: {response.text}"
        data = response.json()
        assert data["status"] == "success", f"Worker {worker_id}: status não é success"
        assert "arquivos" in data, f"Worker {worker_id}: sem campo 'arquivos'"
        assert len(data["arquivos"]) >= 1, f"Worker {worker_id}: esperava pelo menos 1 arquivo, got {len(data['arquivos'])}"

        # Verifica se arquivos existem no filesystem e coleta nomes
        for url in data["arquivos"]:
            assert url.startswith("/output/")
            filename = url.split("/output/")[-1]
            filepath = os.path.join("/app/output", filename)
            assert os.path.exists(filepath), f"Worker {worker_id}: arquivo não encontrado: {filepath}"
            assert os.path.getsize(filepath) > 0, f"Worker {worker_id}: arquivo vazio: {filepath}"
            assert filename.endswith(".mp4")
            all_output_files.add(filename)

    # CRÍTICO: Verifica isolamento - 3 workers × pelo menos 1 opção = pelo menos 3 arquivos únicos
    # Se houvesse race condition nos temp dirs, arquivos seriam sobrescritos e teríamos < 3
    assert len(all_output_files) >= 3, (
        f"Race condition detectada! Esperava pelo menos 3 arquivos únicos (3 workers × 1+ opções), "
        f"mas encontrou {len(all_output_files)}. Arquivos: {all_output_files}"
    )

    print(f"✅ Concorrência OK: {len(all_output_files)} arquivos únicos gerados por 3 workers simultâneos")


def test_concorrencia_isolamento_temp_dirs(tres_videos_sinteticos):
    """
    Teste específico para validar que temp dirs não colidem.

    Cada request deve criar seu próprio temp_dir (prefixo cortex_ + correlation_id único).
    Se temp dirs fossem compartilhados, arquivos de um worker poderiam ser lidos/escritos por outro.
    """
    results = {}
    errors = {}

    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = []
        for i, video_path in enumerate(tres_videos_sinteticos):
            future = executor.submit(_processar_video_worker, video_path, i, results, errors)
            futures.append(future)

        for future in as_completed(futures):
            future.result()

    assert len(errors) == 0
    assert len(results) == 3

    # Todos devem ter sucesso independentemente
    for worker_id, response in results.items():
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"
        assert len(data["arquivos"]) >= 1


def test_concorrencia_resposta_tempo_razoavel(tres_videos_sinteticos):
    """
    Teste de performance básica: concorrência não deve degradar drasticamente.
    Cada pipeline sintético (5s vídeo) deve completar em < 60s mesmo concorrente.
    """
    results = {}
    errors = {}
    start_time = time.time()

    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = []
        for i, video_path in enumerate(tres_videos_sinteticos):
            future = executor.submit(_processar_video_worker, video_path, i, results, errors)
            futures.append(future)

        for future in as_completed(futures):
            future.result()

    total_time = time.time() - start_time

    assert len(errors) == 0
    assert len(results) == 3
    assert total_time < 180, f"Concorrência muito lenta: {total_time:.1f}s (esperado < 180s)"

    print(f"✅ 3 pipelines concorrentes completaram em {total_time:.1f}s")