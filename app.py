import sys
import os
import subprocess
import json
import uuid
import threading
import queue
import traceback
import time
import concurrent.futures
from flask import Flask, request, jsonify, Response, send_from_directory
from flask_cors import CORS

# Tenta importar audioop. No Python 3.13+, se falhar, tenta usar a biblioteca de compatibilidade audioop-lts ou instala de forma automática.
try:
    import audioop
except ImportError:
    try:
        import audioop_lts as audioop
        sys.modules['audioop'] = audioop
    except ImportError:
        # Tenta carregar o path do Termux caso ainda seja necessário em algum ambiente específico
        sys.path.append('/data/data/com.termux/files/usr/lib/python3.13/site-packages')
        try:
            import audioop
        except ImportError:
            # Se ainda assim falhar e estiver em Python 3.13+, tenta instalar automaticamente o pacote de compatibilidade
            try:
                import subprocess
                subprocess.run([sys.executable, "-m", "pip", "install", "audioop-lts"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                import audioop_lts as audioop
                sys.modules['audioop'] = audioop
            except Exception:
                pass

from pydub import silence
from pydub import AudioSegment

# Configurações do Flask e CORS
app = Flask(__name__)
# Habilita CORS para permitir que o frontend separado se comunique com esta API
CORS(app)

UPLOAD_FOLDER = os.path.join(os.getcwd(), 'uploads')
OUTPUT_FOLDER = os.path.join(os.getcwd(), 'outputs')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(OUTPUT_FOLDER, exist_ok=True)

app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['OUTPUT_FOLDER'] = OUTPUT_FOLDER
# Limite máximo de upload (ex: 800 megabytes)
app.config['MAX_CONTENT_LENGTH'] = 800 * 1024 * 1024 

# Dicionário global para monitorar o status das tarefas e seus logs
tasks = {}

# Instâncias globais para o Whisper (lazy loading com bloqueio de concorrência)
whisper_model = None
whisper_lock = threading.Lock()

def save_task_to_disk(task_id):
    """Salva os metadados da tarefa no disco para persistência entre reinicializações do servidor."""
    if task_id not in tasks:
        return
    task = tasks[task_id]
    serializable_task = {
        'status': task.get('status'),
        'output_path': task.get('output_path'),
        'output_filename': task.get('output_filename'),
        'assets': task.get('assets', []),
        'logs': task.get('logs', [])
    }
    meta_path = os.path.join(app.config['UPLOAD_FOLDER'], f"meta_{task_id}.json")
    try:
        with open(meta_path, 'w', encoding='utf-8') as f:
            json.dump(serializable_task, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[Persistência] Erro ao salvar metadados da tarefa {task_id}: {e}")

def load_task_from_disk(task_id):
    """Carrega os metadados da tarefa do disco se o servidor tiver sido reiniciado."""
    meta_path = os.path.join(app.config['UPLOAD_FOLDER'], f"meta_{task_id}.json")
    if not os.path.exists(meta_path):
        return None
    try:
        with open(meta_path, 'r', encoding='utf-8') as f:
            task_data = json.load(f)
        task_data['queue'] = queue.Queue()
        return task_data
    except Exception as e:
        print(f"[Persistência] Erro ao carregar metadados da tarefa {task_id}: {e}")
        return None

def get_active_task(task_id):
    """Retorna a tarefa ativa da memória ou tenta restaurá-la do disco."""
    if task_id not in tasks:
        loaded_task = load_task_from_disk(task_id)
        if loaded_task:
            tasks[task_id] = loaded_task
    return tasks.get(task_id)

@app.errorhandler(413)
def request_entity_too_large(error):
    """Retorna uma resposta explicativa em JSON se o arquivo de vídeo ultrapassar o limite configurado."""
    return jsonify({
        'error': 'O arquivo enviado excede o limite máximo permitido de 800 MB no servidor.'
    }), 413

def auto_cleanup_old_files(max_age_seconds=3600):
    """
    Varre as pastas de uploads e outputs e remove arquivos com mais de 1 hora de existência.
    Evita que o armazenamento da VPS fique saturado por acúmulo de arquivos antigos.
    """
    now = time.time()
    for folder in [UPLOAD_FOLDER, OUTPUT_FOLDER]:
        if not os.path.exists(folder):
            continue
        for filename in os.listdir(folder):
            file_path = os.path.join(folder, filename)
            try:
                if os.path.isdir(file_path):
                    continue
                file_age = now - os.path.getmtime(file_path)
                if file_age > max_age_seconds:
                    os.remove(file_path)
                    print(f"[Auto-Cleanup] Arquivo antigo removido para liberar espaço: {file_path}")
            except Exception as e:
                print(f"[Auto-Cleanup] Não foi possível remover {file_path}: {e}")

def detect_fps_mode_option():
    """
    Detecta dinamicamente se o FFmpeg instalado suporta a opção '-fps_mode'.
    Caso contrário, retorna a opção clássica '-vsync' para retrocompatibilidade.
    """
    try:
        result = subprocess.run(["ffmpeg", "-nostdin", "-help"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=3, stdin=subprocess.DEVNULL)
        if "fps_mode" in result.stdout or "fps_mode" in result.stderr:
            return ["-fps_mode", "cfr"]
    except Exception:
        pass
    return ["-vsync", "cfr"]

# Armazena a opção de sincronização de FPS ideal para o ambiente atual
FPS_SYNC_OPTION = detect_fps_mode_option()

def get_video_info(video_path):
    """Obtém largura, altura, duração e frame rate do vídeo usando ffprobe."""
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_streams", "-of", "json", video_path
    ]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    info = json.loads(result.stdout)["streams"][0]

    if "duration" not in info:
        cmd_dur = [
            "ffprobe", "-v", "error", 
            "-show_entries", "format=duration", 
            "-of", "json", video_path
        ]
        res_dur = subprocess.run(cmd_dur, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
        duration = float(json.loads(res_dur.stdout)["format"]["duration"])
    else:
        duration = float(info["duration"])
        
    r_frame_rate = info.get("r_frame_rate", "30/1")
    if "/" in r_frame_rate:
        num, den = r_frame_rate.split("/")
        fps = float(num) / float(den) if float(den) != 0 else 30.0
    else:
        fps = float(r_frame_rate)
        
    if fps <= 0 or fps > 120:
        fps = 30.0
        
    width = int(info["width"])
    height = int(info["height"])
    
    rotation = 0
    if "tags" in info and "rotate" in info["tags"]:
        rotation = int(float(info["tags"]["rotate"]))
    elif "side_data_list" in info:
        for side_data in info["side_data_list"]:
            if "rotation" in side_data:
                rotation = int(float(side_data["rotation"]))
                
    if abs(rotation) in [90, 270, -90, -270]:
        width, height = height, width
        
    return width, height, duration, fps

def get_speech_intervals(audio_path, silence_thresh, min_silence_len, padding_ms):
    """Lê o arquivo de áudio e detecta os intervalos falados (com padding e mesclagem)."""
    audio = AudioSegment.from_wav(audio_path)
    audio_duration_ms = len(audio)
    
    atividades_ms = silence.detect_nonsilent(
        audio, 
        min_silence_len=min_silence_len, 
        silence_thresh=silence_thresh
    )
    
    if not atividades_ms:
        return [[0.0, audio_duration_ms / 1000.0]]
        
    trechos_com_padding = []
    for start, end in atividades_ms:
        p_start = max(0, start - padding_ms)
        p_end = min(audio_duration_ms, end + padding_ms)
        trechos_com_padding.append([p_start, p_end])
        
    trechos_finais_ms = []
    curr_start, curr_end = trechos_com_padding[0]
    for next_start, next_end in trechos_com_padding[1:]:
        if next_start <= curr_end:
            curr_end = max(curr_end, next_end)
        else:
            trechos_finais_ms.append((curr_start, curr_end))
            curr_start, curr_end = next_start, next_end
    trechos_finais_ms.append((curr_start, curr_end))
    
    return [[round(s / 1000.0, 3), round(e / 1000.0, 3)] for s, e in trechos_finais_ms]

def generate_ass_file(captions, style_font_size, style_text_color, style_stroke_color, style_stroke_width, style_case_type, style_pos_y, ass_path):
    """Gera um arquivo de legenda estruturado .ASS para permitir a estilização profissional e gravação precisa no FFmpeg."""
    def rgb_to_ass_abgr(hex_str):
        hex_str = str(hex_str).lstrip('#')
        if len(hex_str) == 6:
            r, g, b = hex_str[0:2], hex_str[2:4], hex_str[4:6]
            return f"&H00{b}{g}{r}"
        return "&H00FFFFFF"

    primary_color = rgb_to_ass_abgr(style_text_color)
    outline_color = rgb_to_ass_abgr(style_stroke_color)
    
    # Redimensiona proporções baseado em um player virtual com altura de 400px escalado para o alvo de 1280x720
    scale_ratio = 720.0 / 400.0
    font_size = int(float(style_font_size) * scale_ratio)
    outline = float(style_stroke_width) * scale_ratio
    margin_v = int(float(style_pos_y) * scale_ratio)

    ass_header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1280
PlayResY: 720

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,{font_size},{primary_color},&H000000FF,{outline_color},&H80000000,-1,0,0,0,100,100,0,0,1,{outline:.1f},1,2,10,10,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    
    def format_ass_time(seconds):
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = seconds % 60
        centiseconds = int(round((secs % 1) * 100))
        secs = int(secs)
        if centiseconds == 100:
            secs += 1
            centiseconds = 0
        return f"{hours}:{minutes:02d}:{secs:02d}.{centiseconds:02d}"

    dialogues = []
    for word_info in captions:
        word = word_info.get('word', '').strip()
        if not word:
            continue
        if style_case_type == 'uppercase':
            word = word.upper()
        elif style_case_type == 'lowercase':
            word = word.lower()
        
        start_str = format_ass_time(word_info.get('start', 0))
        end_str = format_ass_time(word_info.get('end', 0))
        
        dialogues.append(f"Dialogue: 0,{start_str},{end_str},Default,,0,0,0,,{word}")

    with open(ass_path, "w", encoding="utf-8") as f:
        f.write(ass_header)
        f.write("\n".join(dialogues))

def edit_video_task(task_id, output_path, params):
    """Função executada em segundo plano para processar os assets do projeto e mesclá-los no resultado final."""
    def log(message):
        print(f"[{task_id}] {message}")
        task = get_active_task(task_id)
        if task:
            if 'logs' not in task:
                task['logs'] = []
            task['logs'].append(message)
            task['queue'].put(message)
            save_task_to_disk(task_id)

    try:
        task = get_active_task(task_id)
        if not task:
            raise RuntimeError("Tarefa não encontrada na memória.")
        
        assets = task.get('assets', [])
        if not assets:
            raise RuntimeError("Nenhum arquivo de mídia cadastrado para renderização.")

        log("🎵 1. Analisando todos os trechos falados cadastrados nos assets do projeto...")
        
        contrast = float(params.get('contrast', 1.15))
        brightness = float(params.get('brightness', -0.02))
        saturation = float(params.get('saturation', 1.12))
        sharpness = float(params.get('sharpness', 0.8))
        beauty_filter = float(params.get('beauty_filter', 0.0))
        smooth_zoom_threshold = float(params.get('smooth_zoom_threshold', 2.5))
        smooth_zoom_rate = float(params.get('smooth_zoom_rate', 0.04))
        static_zoom_factor = float(params.get('static_zoom_factor', 1.25))
        wide_zoom_max = float(params.get('wide_zoom_max', 1.18))
        closeup_zoom_start = float(params.get('closeup_zoom_start', 1.22))
        closeup_zoom_max = float(params.get('closeup_zoom_max', 1.40))

        # Define as dimensões padrões de saída conforme o primeiro asset cadastrado
        target_w = (assets[0]['w'] // 2) * 2
        target_h = (assets[0]['h'] // 2) * 2
        fps = assets[0]['fps']

        log(f"📐 Dimensões de saída de projeto: {target_w}x{target_h} ({fps:.2f} FPS)")
        log(f"📺 Restauração visual ativada: Contraste (+15%), Nitidez Luma ({sharpness}), Suavização ({beauty_filter})")

        # Agrupa os trechos de todos os assets sequencialmente
        segments_to_render = []
        segment_global_idx = 0
        
        for asset in assets:
            video_path = asset['video_path']
            video_duration = asset['duration']
            intervals = asset.get('intervals', [])
            
            for start_sec, end_sec in intervals:
                if start_sec >= video_duration:
                    continue
                end_sec = min(end_sec, video_duration)
                duracao_trecho = end_sec - start_sec
                if duracao_trecho <= 0.05:
                    continue
                
                segments_to_render.append({
                    'global_idx': segment_global_idx,
                    'video_path': video_path,
                    'start_sec': start_sec,
                    'end_sec': end_sec,
                    'duracao_trecho': duracao_trecho,
                    'fps': asset['fps'],
                    'w': asset['w'],
                    'h': asset['h']
                })
                segment_global_idx += 1

        total_segments = len(segments_to_render)
        if total_segments == 0:
            raise RuntimeError("Nenhum trecho de áudio/vídeo válido foi gerado para renderização.")

        log(f"🎬 2. Renderizando {total_segments} trechos de vídeo em paralelo para máximo desempenho...")

        temp_dir = os.path.join(app.config['OUTPUT_FOLDER'], f"temp_segs_{task_id}")
        os.makedirs(temp_dir, exist_ok=True)
        segment_files = [None] * total_segments

        def render_segment(item):
            seg = item
            idx_in_valid = seg['global_idx']
            start_sec = seg['start_sec']
            end_sec = seg['end_sec']
            duracao_trecho = seg['duracao_trecho']
            video_path = seg['video_path']
            seg_fps = seg['fps']
            
            temp_seg_path = os.path.join(temp_dir, f"seg_{idx_in_valid:04d}.mkv")

            # Alterna close-up
            is_close_up = (idx_in_valid % 2 == 1)

            scale_up_w = int(((target_w * 1.2) // 2) * 2)
            scale_up_h = int(((target_h * 1.2) // 2) * 2)

            # Padroniza proporção de entrada para o target final
            scale_input_filter = f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,setsar=1"

            if not is_close_up:
                if duracao_trecho >= smooth_zoom_threshold:
                    video_filters = (
                        f"{scale_input_filter},"
                        f"scale={scale_up_w}:{scale_up_h}:flags=fast_bilinear,"
                        f"zoompan=z='min(1.00+(in*{smooth_zoom_rate}/{seg_fps:.2f}),{wide_zoom_max:.2f})':"
                        f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={scale_up_w}x{scale_up_h}:fps={seg_fps:.2f},"
                        f"scale={target_w}:{target_h}:flags=fast_bilinear"
                    )
                else:
                    video_filters = (
                        f"{scale_input_filter},"
                        f"scale={target_w}:{target_h}:flags=fast_bilinear"
                    )
            else:
                if duracao_trecho >= smooth_zoom_threshold:
                    video_filters = (
                        f"{scale_input_filter},"
                        f"scale={scale_up_w}:{scale_up_h}:flags=fast_bilinear,"
                        f"zoompan=z='min({closeup_zoom_start:.2f}+(in*{smooth_zoom_rate}/{seg_fps:.2f}),{closeup_zoom_max:.2f})':"
                        f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={scale_up_w}x{scale_up_h}:fps={seg_fps:.2f},"
                        f"scale={target_w}:{target_h}:flags=fast_bilinear"
                    )
                else:
                    crop_w = int((target_w / static_zoom_factor) // 2 * 2)
                    crop_h = int((target_h / static_zoom_factor) // 2 * 2)
                    x = int(round((target_w - crop_w) / 2))
                    y = int(round((target_h - crop_h) / 2))
                    video_filters = (
                        f"{scale_input_filter},"
                        f"crop={crop_w}:{crop_h}:{x}:{y},"
                        f"scale={target_w}:{target_h}:flags=fast_bilinear"
                    )

            beauty_str = f"smartblur=lr={beauty_filter}:ls=1.0:lt=15," if beauty_filter > 0.0 else ""
            global_video_filters = (
                f"{beauty_str}"
                f"eq=contrast={contrast}:brightness={brightness}:saturation={saturation},"
                f"unsharp=luma_msize_x=3:luma_msize_y=3:luma_amount={sharpness}:chroma_msize_x=3:chroma_msize_y=3:chroma_amount=0,"
                f"setpts=PTS-STARTPTS"
            )

            audio_filters = (
                "asetpts=PTS-STARTPTS,"
                "aresample=async=1,"
                "afftdn=nr=10:nf=-40,"
                "volume=1.6,"
                "apad"
            )

            cmd = [
                "ffmpeg", "-nostdin", "-y", "-hide_banner",
                "-ss", f"{start_sec:.3f}",
                "-to", f"{end_sec:.3f}",
                "-i", video_path,
                "-vf", f"{video_filters},{global_video_filters}",
                "-af", audio_filters,
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-tune", "fastdecode",
                "-crf", "23",
                "-c:a", "aac",
                "-b:a", "192k",
                "-ar", "16000",
                "-ac", "1",
                "-pix_fmt", "yuv420p",
                "-colorspace", "bt709",
                "-color_trc", "bt709",
                "-color_primaries", "bt709"
            ]
            cmd.extend(FPS_SYNC_OPTION)
            cmd.extend(["-shortest", "-threads", "2", temp_seg_path])

            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
            if proc.returncode != 0:
                raise RuntimeError(f"FFmpeg falhou no trecho {idx_in_valid}: {proc.stderr}")
            return idx_in_valid, temp_seg_path

        completed_count = 0
        max_workers = max(1, (os.cpu_count() or 4) - 1)
        
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(render_segment, seg): seg for seg in segments_to_render}
            
            for future in concurrent.futures.as_completed(futures):
                try:
                    idx_in_valid, seg_path = future.result()
                    segment_files[idx_in_valid] = seg_path
                    completed_count += 1
                    percent = int((completed_count / total_segments) * 100)
                    
                    task = get_active_task(task_id)
                    if task:
                        task['progress'] = percent
                    log(f"[Progresso] Trecho {completed_count}/{total_segments} concluído ({percent}%)")
                except Exception as exc:
                    log(f"❌ Erro na renderização paralela de trechos: {exc}")
                    raise exc

        log("🔄 3. Mesclando todos os trechos renderizados com concatenação ultrarrápida...")
        concat_list_path = os.path.join(temp_dir, "concat_list.txt")
        with open(concat_list_path, "w", encoding="utf-8") as f:
            for seg_file in segment_files:
                if seg_file and os.path.exists(seg_file):
                    safe_path = seg_file.replace("\\", "/")
                    f.write(f"file '{safe_path}'\n")

        captions = params.get('captions', [])
        
        if captions:
            temp_output_path = os.path.join(app.config['OUTPUT_FOLDER'], f"temp_merged_{task_id}.mp4")
            concat_dest = temp_output_path
        else:
            concat_dest = output_path

        ffmpeg_concat_cmd = [
            "ffmpeg", "-nostdin", "-y", "-hide_banner",
            "-f", "concat",
            "-safe", "0",
            "-i", concat_list_path,
            "-c", "copy",
            concat_dest
        ]

        concat_proc = subprocess.run(ffmpeg_concat_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
        if concat_proc.returncode != 0:
            raise RuntimeError(f"FFmpeg concat falhou: {concat_proc.stderr}")

        # Se houver legendas ativas, executa a gravação direta (hardburning) no arquivo final
        if captions:
            log("📝 3.5. Gravando legendas personalizadas diretamente no arquivo de vídeo de saída...")
            ass_filename = f"subs_{task_id}.ass"
            ass_path = os.path.join(app.config['OUTPUT_FOLDER'], ass_filename)
            
            try:
                generate_ass_file(
                    captions=captions,
                    style_font_size=params.get('caption_font_size', 24),
                    style_text_color=params.get('caption_text_color', '#ffffff'),
                    style_stroke_color=params.get('caption_stroke_color', '#000000'),
                    style_stroke_width=params.get('caption_stroke_width', 1.5),
                    style_case_type=params.get('caption_case_type', 'uppercase'),
                    style_pos_y=params.get('caption_pos_y', 32),
                    ass_path=ass_path
                )
                
                escaped_ass_path = ass_path.replace("\\", "/").replace(":", "\\:")
                
                burn_cmd = [
                    "ffmpeg", "-nostdin", "-y", "-hide_banner",
                    "-i", temp_output_path,
                    "-vf", f"subtitles='{escaped_ass_path}'",
                    "-c:v", "libx264",
                    "-preset", "ultrafast",
                    "-crf", "23",
                    "-c:a", "copy",
                    output_path
                ]
                
                burn_proc = subprocess.run(burn_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
                if burn_proc.returncode != 0:
                    raise RuntimeError(f"FFmpeg hardburn falhou: {burn_proc.stderr}")
                    
            finally:
                if os.path.exists(ass_path):
                    try:
                        os.remove(ass_path)
                    except Exception:
                        pass
                if os.path.exists(temp_output_path):
                    try:
                        os.remove(temp_output_path)
                    except Exception:
                        pass

        log("🧹 4. Limpando arquivos temporários do servidor...")
        for seg_file in segment_files:
            if seg_file and os.path.exists(seg_file):
                try:
                    os.remove(seg_file)
                except Exception:
                    pass
        try:
            os.remove(concat_list_path)
            os.rmdir(temp_dir)
        except Exception:
            pass

        log("✨ Processo concluído com sucesso!")
        task = get_active_task(task_id)
        if task:
            task['status'] = 'completed'
            task['progress'] = 100
            save_task_to_disk(task_id)

    except Exception as e:
        log(f"❌ Erro crítico no processamento: {str(e)}")
        task = get_active_task(task_id)
        if task:
            task['status'] = 'failed'
            save_task_to_disk(task_id)


def check_has_audio(video_path):
    cmd = ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_type", "-of", "json", video_path]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
        data = json.loads(res.stdout)
        return len(data.get("streams", [])) > 0
    except Exception:
        return False

# --- ROTAS DA API ---

@app.route('/api/captions/<task_id>', methods=['POST'])
def generate_captions(task_id):
    try:
        task = get_active_task(task_id)
        if not task:
            return jsonify({'error': 'Tarefa não encontrada'}), 404
        
        data = request.json or {}
        client_assets = data.get('assets', [])
        if not client_assets:
            return jsonify({'error': 'Nenhum trecho de mídia enviado para transcrição.'}), 400
        
        combined_audio = AudioSegment.empty()
        
        # Reconstrói o áudio linear do projeto com base no estado atual da timeline
        for asset in client_assets:
            local_asset = None
            for a in task.get('assets', []):
                if a['id'] == asset.get('id'):
                    local_asset = a
                    break
            
            if not local_asset:
                continue
                
            audio_path = local_asset.get('audio_cache_path')
            if not audio_path or not os.path.exists(audio_path):
                audio_path = os.path.join(app.config['UPLOAD_FOLDER'], f"audio_{local_asset['id']}.wav")
                subprocess.run([
                    "ffmpeg", "-nostdin", "-y", "-i", local_asset['video_path'], 
                    "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", audio_path
                ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
                local_asset['audio_cache_path'] = audio_path
                save_task_to_disk(task_id)
            
            if not os.path.exists(audio_path):
                continue
                
            audio = AudioSegment.from_wav(audio_path)
            
            intervals = asset.get('intervals', [])
            for interval in intervals:
                start_sec, end_sec = interval[0], interval[1]
                start_ms = int(start_sec * 1000)
                end_ms = int(end_sec * 1000)
                chunk = audio[start_ms:end_ms]
                combined_audio += chunk
                
        if len(combined_audio) == 0:
            return jsonify({'error': 'Nenhum áudio válido para transcrever.'}), 400
            
        # Exporta o áudio concatenado em arquivo temporário para processamento pelo Whisper
        temp_wav_name = f"temp_transcribe_{task_id}_{uuid.uuid4().hex}.wav"
        temp_wav_path = os.path.join(app.config['OUTPUT_FOLDER'], temp_wav_name)
        combined_audio.export(temp_wav_path, format="wav")
        
        # Carrega o modelo de forma única (lazy loading) e executa a transcrição de forma segura
        global whisper_model
        with whisper_lock:
            if whisper_model is None:
                import stable_whisper
                whisper_model = stable_whisper.load_model('base', device='cpu')
            
            # Executa a transcrição forçando idioma Português e desativando FP16 no CPU para evitar warnings/erros
            result = whisper_model.transcribe(temp_wav_path, language='pt', fp16=False)
        
        # Estrutura a resposta final baseada no formato solicitado
        words_list = []
        for word in result.all_words():
            words_list.append({
                'word': word.word.strip(),
                'start': round(word.start, 3),
                'end': round(word.end, 3)
            })
            
        # Remove o arquivo temporário gerado no servidor
        try:
            os.remove(temp_wav_path)
        except Exception:
            pass
            
        return jsonify({
            'status': 'success',
            'words': words_list
        })
        
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': f'Falha ao gerar legendas: {str(e)}'}), 500

@app.route('/')
def index():
    """Rota raiz indicando que a API está operante."""
    return jsonify({
        "status": "online",
        "message": "API de Edição de Vídeo está rodando corretamente."
    }), 200

@app.route('/upload', methods=['POST'])
def upload():
    try:
        auto_cleanup_old_files()

        if 'file' not in request.files:
            return jsonify({'error': 'Nenhum formulário de arquivo de mídia foi enviado.'}), 400
        
        file = request.files['file']
        if file.filename == '':
            return jsonify({'error': 'O arquivo selecionado no seu dispositivo está sem nome ou vazio.'}), 400

        existing_task_id = request.form.get('task_id')
        print(f"[DEBUG] upload - task_id recebido do formulário: {existing_task_id}")
        
        asset_id = str(uuid.uuid4())
        ext = os.path.splitext(file.filename)[1] or '.mp4'
        input_filename = f"asset_{asset_id}{ext}"
        
        os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
        os.makedirs(app.config['OUTPUT_FOLDER'], exist_ok=True)
        
        video_path = os.path.join(app.config['UPLOAD_FOLDER'], input_filename)
        
        try:
            file.save(video_path)
        except Exception as write_error:
            return jsonify({
                'error': f'Falha física de permissão/escrita no disco da VPS: {str(write_error)}.'
            }), 500

        if not os.path.exists(video_path) or os.path.getsize(video_path) == 0:
            return jsonify({
                'error': 'O arquivo de vídeo gravado no servidor possui zero bytes. Certifique-se de que o disco não está cheio.'
            }), 500

        try:
            w, h, duration, fps = get_video_info(video_path)
        except Exception as probe_error:
            print(f"[Aviso] ffprobe indisponível ou falhou: {str(probe_error)}. Usando fallback básico.")
            w, h, duration, fps = 1920, 1080, 10.0, 30.0

        audio_cache_path = os.path.join(app.config['UPLOAD_FOLDER'], f"audio_{asset_id}.wav")
        try:
            subprocess.run([
                "ffmpeg", "-nostdin", "-y", "-i", video_path, 
                "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", audio_cache_path
            ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
            
            intervals = get_speech_intervals(audio_cache_path, -35.0, 500, 120)
        except Exception as audio_error:
            print(f"[Aviso] Erro na geração da trilha de áudio: {str(audio_error)}. Ativando fallback de visualização sem cortes.")
            intervals = [[0.0, duration]]

        new_asset = {
            'id': asset_id,
            'video_path': video_path,
            'audio_cache_path': audio_cache_path,
            'w': w,
            'h': h,
            'duration': duration,
            'fps': fps,
            'intervals': intervals
        }

        if existing_task_id:
            task = get_active_task(existing_task_id)
            if task:
                if 'assets' not in task:
                    task['assets'] = [{
                        'id': existing_task_id,
                        'video_path': task.get('video_path'),
                        'audio_cache_path': task.get('audio_cache_path'),
                        'w': task.get('w', 1920),
                        'h': task.get('h', 1080),
                        'duration': task.get('duration', 10.0),
                        'fps': task.get('fps', 30.0),
                        'intervals': task.get('intervals', [])
                    }]
                task['assets'].append(new_asset)
                save_task_to_disk(existing_task_id)
                
                return jsonify({
                    'task_id': existing_task_id,
                    'assets': task['assets']
                })
            else:
                return jsonify({'error': 'Tarefa ativa não encontrada'}), 404

        task_id = str(uuid.uuid4())
        output_filename = f"output_{task_id}.mp4"
        output_path = os.path.join(app.config['OUTPUT_FOLDER'], output_filename)
        
        tasks[task_id] = {
            'status': 'idle',
            'queue': queue.Queue(),
            'output_path': output_path,
            'output_filename': output_filename,
            'assets': [new_asset],
            'logs': ["📥 Primeiro vídeo recebido e processado com sucesso."]
        }
        save_task_to_disk(task_id)

        return jsonify({
            'task_id': task_id,
            'assets': [new_asset]
        })

    except Exception as e:
        traceback.print_exc()
        return jsonify({
            'error': f'Falha crítica ao receber o vídeo: {str(e)}'
        }), 500

@app.route('/task/<task_id>', methods=['GET'])
def get_task(task_id):
    """Retorna metadados e estado atual de uma tarefa ativa para ressincronização."""
    task = get_active_task(task_id)
    if not task:
        return jsonify({'error': 'Tarefa não encontrada'}), 404
    
    if 'assets' not in task:
        task['assets'] = [{
            'id': task_id,
            'video_path': task.get('video_path'),
            'audio_cache_path': task.get('audio_cache_path'),
            'w': task.get('w', 1920),
            'h': task.get('h', 1080),
            'duration': task.get('duration', 10.0),
            'fps': task.get('fps', 30.0),
            'intervals': task.get('intervals', [])
        }]
        
    return jsonify({
        'task_id': task_id,
        'status': task['status'],
        'assets': task['assets'],
        'duration': sum(a['duration'] for a in task['assets'])
    })

@app.route('/stream-input/<task_id>/<asset_id>')
def stream_input_asset(task_id, asset_id):
    """Envia o arquivo bruto de entrada de um asset específico com suporte a range requests."""
    task = get_active_task(task_id)
    if not task:
        return "Tarefa inexistente no servidor.", 404
    
    asset = None
    for a in task.get('assets', []):
        if a['id'] == asset_id:
            asset = a
            break
            
    if not asset:
        if 'video_path' in task and os.path.basename(task['video_path']).startswith(f"asset_{asset_id}"):
            video_path = task['video_path']
        else:
            return "Asset não encontrado.", 404
    else:
        video_path = asset['video_path']
        
    if not os.path.exists(video_path):
        return "Arquivo bruto indisponível ou já deletado após renderização.", 410
    
    directory = app.config['UPLOAD_FOLDER']
    filename = os.path.basename(video_path)
    response = send_from_directory(directory, filename, conditional=True)
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

@app.route('/stream-input/<task_id>')
def stream_input(task_id):
    """Envia o arquivo do primeiro asset (para retrocompatibilidade)."""
    task = get_active_task(task_id)
    if not task:
        return "Tarefa inexistente no servidor.", 404
    
    assets = task.get('assets', [])
    if assets:
        video_path = assets[0]['video_path']
    else:
        video_path = task.get('video_path')
        
    if not video_path or not os.path.exists(video_path):
        return "Arquivo bruto indisponível.", 410
        
    directory = app.config['UPLOAD_FOLDER']
    filename = os.path.basename(video_path)
    return send_from_directory(directory, filename, conditional=True)

@app.route('/sync/<task_id>', methods=['POST'])
def sync_task(task_id):
    """Sincroniza a ordem e os splits (divisões) dos assets manipulados no frontend com o backend."""
    task = get_active_task(task_id)
    if not task:
        return jsonify({'error': 'Tarefa não encontrada'}), 404
    
    data = request.json or {}
    if 'assets' in data:
        task['assets'] = data['assets']
        save_task_to_disk(task_id)
    
    return jsonify({'status': 'ok'})

@app.route('/analyze/<task_id>', methods=['POST'])
def analyze(task_id):
    """Gera um novo mapeamento de silêncio sob demanda para todos os assets da tarefa."""
    task = get_active_task(task_id)
    if not task:
        return jsonify({'error': 'Tarefa não encontrada'}), 404
    
    data = request.json or {}
    silence_thresh = float(data.get('silence_thresh', -35))
    min_silence_len = int(data.get('min_silence_len', 500))
    padding_ms = int(data.get('padding_ms', 120))

    assets = task.get('assets', [])
    if not assets and 'video_path' in task:
        assets = [{
            'id': task_id,
            'video_path': task['video_path'],
            'audio_cache_path': task['audio_cache_path'],
            'w': task['w'],
            'h': task['h'],
            'duration': task['duration'],
            'fps': task['fps'],
            'intervals': task.get('intervals', [])
        }]
        task['assets'] = assets

    for asset in assets:
        audio_cache_path = asset['audio_cache_path']
        if not os.path.exists(audio_cache_path):
            try:
                subprocess.run([
                    "ffmpeg", "-nostdin", "-y", "-i", asset['video_path'], 
                    "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", audio_cache_path
                ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
            except Exception as e:
                return jsonify({'error': f"Falha ao gerar áudio de cache para o asset {asset['id']}: {str(e)}"}), 500

        try:
            intervals = get_speech_intervals(audio_cache_path, silence_thresh, min_silence_len, padding_ms)
            asset['intervals'] = intervals
        except Exception as e:
            return jsonify({'error': f"Falha ao analisar silêncios no asset {asset['id']}: {str(e)}"}), 500

    save_task_to_disk(task_id)
    return jsonify({'assets': assets})

@app.route('/render/<task_id>', methods=['POST'])
def render(task_id):
    """Aciona a thread de processamento pesado usando os dados de ajuste finais do usuário."""
    task = get_active_task(task_id)
    if not task:
        return jsonify({'error': 'Tarefa não encontrada'}), 404

    params = request.json or {}

    task['status'] = 'processing'
    task['queue'] = queue.Queue()
    task['logs'] = []
    save_task_to_disk(task_id)

    thread = threading.Thread(
        target=edit_video_task, 
        args=(task_id, task['output_path'], params)
    )
    thread.daemon = True
    thread.start()

    return jsonify({'status': 'processing'})

@app.route('/stream/<task_id>')
def stream(task_id):
    """Retorna logs em tempo real para o navegador usando o protocolo SSE (Server-Sent Events)"""
    def event_stream():
        task = get_active_task(task_id)
        if not task:
            yield f"data: {json.dumps({'status': 'failed', 'log': 'Tarefa inexistente'})}\n\n"
            return

        # Limpa qualquer log pendente na fila para evitar duplicatas ao reconectar
        q = task['queue']
        while not q.empty():
            try:
                q.get_nowait()
            except queue.Empty:
                break

        # Envia primeiro o histórico completo de logs salvos
        historical_logs = task.get('logs', [])
        for old_log in historical_logs:
            payload = {
                'status': task['status'],
                'log': old_log,
                'progress': task.get('progress', 0)
            }
            yield f"data: {json.dumps(payload)}\n\n"

        while True:
            try:
                log_message = q.get(timeout=10.0)
                payload = {
                    'status': task['status'],
                    'log': log_message,
                    'progress': task.get('progress', 0)
                }
                yield f"data: {json.dumps(payload)}\n\n"
            except queue.Empty:
                payload = {
                    'status': task['status'],
                    'log': None,
                    'progress': task.get('progress', 0)
                }
                yield f"data: {json.dumps(payload)}\n\n"

            if task['status'] in ['completed', 'failed']:
                payload = {
                    'status': task['status'],
                    'log': "Fim da transmissão de dados.",
                    'progress': task.get('progress', 100)
                }
                yield f"data: {json.dumps(payload)}\n\n"
                break

    return Response(event_stream(), mimetype="text/event-stream")

@app.route('/download/<task_id>')
def download(task_id):
    task = get_active_task(task_id)
    if not task or task['status'] != 'completed':
        return "Arquivo não processado ou indisponível", 404
    
    try:
        response = send_from_directory(
            app.config['OUTPUT_FOLDER'],
            task['output_filename'],
            as_attachment=True,
            download_name=f"video_editado_{task_id}.mp4",
            conditional=True
        )
    except TypeError:
        # Retrocompatibilidade Flask antigo
        response = send_from_directory(
            app.config['OUTPUT_FOLDER'],
            task['output_filename'],
            as_attachment=True,
            attachment_filename=f"video_editado_{task_id}.mp4",
            conditional=True
        )
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

if __name__ == '__main__':
    # Roda com o host exposto para permitir conexões externas
    app.run(host='0.0.0.0', port=5000, debug=True)
    




