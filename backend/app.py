"""
FastAPI Backend для Document Change Agent
"""
import asyncio
import json
import logging
import os
import re
import uuid
from datetime import datetime
from typing import Any, Dict, Optional

import uvicorn
from fastapi import FastAPI, File, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from generate_test_files import generate_test_files
from mcp_client import mcp_client
from parlant_agent import document_agent

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


# Конфигурация
DATA_DIR = os.getenv("DATA_DIR", "/data")
UPLOADS_DIR = os.path.join(DATA_DIR, "uploads")
OUTPUTS_DIR = os.path.join(DATA_DIR, "outputs")
BACKUPS_DIR = os.path.join(DATA_DIR, "backups")

# Создание директорий
for dir_path in [UPLOADS_DIR, OUTPUTS_DIR, BACKUPS_DIR]:
    os.makedirs(dir_path, exist_ok=True)


def sanitize_filename(filename: str) -> str:
    """
    Очистка названия файла от потенциально опасных символов.
    """
    base_name = os.path.basename(filename)
    if not base_name:
        base_name = uuid.uuid4().hex
    name, ext = os.path.splitext(base_name)
    if not ext:
        ext = ".docx"
    elif ext.lower() != ".docx":
        ext = ".docx"
    safe_name = re.sub(r"[^A-Za-z0-9А-Яа-я._-]", "_", name)
    safe_name = safe_name.strip("_") or "document"
    safe_name = safe_name[:120]
    return f"{safe_name}{ext.lower()}"

# FastAPI app
app = FastAPI(
    title="Document Change Agent API",
    description="API для автоматизированного применения изменений к Word документам",
    version="1.0.0"
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Хранилище активных сессий
active_sessions: Dict[str, Dict[str, Any]] = {}

# WebSocket connections
websocket_connections: Dict[str, WebSocket] = {}


# Models
class ProcessRequest(BaseModel):
    source_filename: Optional[str] = None
    changes_filename: Optional[str] = None


class SessionStatus(BaseModel):
    session_id: str
    status: str
    progress: Optional[Dict[str, Any]] = None
    results: Optional[Dict[str, Any]] = None


# Startup event
@app.on_event("startup")
async def startup_event():
    """
    Инициализация при запуске
    """
    logger.info("🚀 Запуск Document Change Agent Backend...")
    
    # Инициализация Parlant агента
    await document_agent.initialize()
    
    logger.info("✓ Backend готов к работе")


# Shutdown event
@app.on_event("shutdown")
async def shutdown_event():
    """
    Cleanup при остановке
    """
    logger.info("🛑 Остановка Document Change Agent Backend...")
    
    # Закрытие Parlant агента
    await document_agent.close()
    
    # Закрытие MCP клиента
    await mcp_client.close()
    
    logger.info("✓ Backend остановлен")


# Health check
@app.get("/health")
async def health_check():
    """
    Проверка состояния сервиса
    """
    return {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "agent_initialized": document_agent.openai_client is not None
    }


# Генерация тестовых файлов
@app.post("/api/generate-test-files")
async def api_generate_test_files():
    """
    Генерация тестовых файлов для демонстрации
    """
    try:
        files = generate_test_files(DATA_DIR)
        
        return {
            "success": True,
            "files": {
                "source": os.path.basename(files["source"]),
                "changes": os.path.basename(files["changes"])
            },
            "message": "Тестовые файлы сгенерированы успешно"
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# Загрузка файлов
@app.post("/api/upload-file")
async def upload_file(
    file: UploadFile = File(...),
    file_type: str = "source"
):
    """
    Загрузка Word документа
    """
    try:
        # Проверка расширения
        if not file.filename.lower().endswith('.docx'):
            raise HTTPException(
                status_code=400,
                detail="Поддерживаются только .docx файлы"
            )

        original_name = file.filename
        filename = sanitize_filename(original_name)
        filepath = os.path.join(UPLOADS_DIR, filename)

        # Предотвращение перезаписи: добавление суффикса
        if os.path.exists(filepath):
            base, ext = os.path.splitext(filename)
            counter = 1
            while True:
                candidate = f"{base}_{counter}{ext}"
                candidate_path = os.path.join(UPLOADS_DIR, candidate)
                if not os.path.exists(candidate_path):
                    filename = candidate
                    filepath = candidate_path
                    break
                counter += 1

        content = await file.read()
        with open(filepath, 'wb') as f:
            f.write(content)
        
        return {
            "success": True,
            "filename": filename,
            "original_filename": original_name,
            "size": len(content),
            "file_type": file_type,
            "message": f"Файл {filename} загружен успешно"
        }
    
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# Запуск обработки
@app.post("/api/process-documents")
async def process_documents(request: ProcessRequest):
    """
    Запуск процесса применения изменений
    """
    try:
        # Создание новой сессии
        session_id = str(uuid.uuid4())
        
        if not request.source_filename or not request.changes_filename:
            raise HTTPException(
                status_code=400,
                detail="Необходимо указать source_filename и changes_filename"
            )

        # Пути к файлам
        source_path = os.path.join(UPLOADS_DIR, request.source_filename)
        changes_path = os.path.join(UPLOADS_DIR, request.changes_filename)
        
        # Проверка существования файлов
        if not os.path.exists(source_path):
            raise HTTPException(
                status_code=404,
                detail=f"Исходный файл {request.source_filename} не найден"
            )
        
        if not os.path.exists(changes_path):
            raise HTTPException(
                status_code=404,
                detail=f"Файл с инструкциями {request.changes_filename} не найден"
            )
        
        # Инициализация сессии
        active_sessions[session_id] = {
            "status": "processing",
            "started_at": datetime.now().isoformat(),
            "source_file": source_path,
            "changes_file": changes_path
        }
        
        # Запуск обработки в фоне
        asyncio.create_task(
            process_documents_task(
                session_id,
                source_path,
                changes_path
            )
        )
        
        return {
            "session_id": session_id,
            "status": "processing",
            "message": "Обработка запущена"
        }
    
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


async def process_documents_task(
    session_id: str,
    source_path: str,
    changes_path: str
):
    """
    Фоновая задача обработки документов
    """
    try:
        logger.info(f"Начало обработки для сессии {session_id}")
        
        # Отправка уведомления о старте
        await send_websocket_update(session_id, {
            "type": "progress",
            "data": {
                "status": "Начало обработки...",
                "progress": 0
            }
        })
        
        # Вызов Parlant агента
        async def progress_callback(payload: Dict[str, Any]):
            await send_websocket_update(session_id, payload)

        result = await document_agent.process_documents(
            source_path,
            changes_path,
            session_id,
            progress_callback=progress_callback
        )
        
        # Обновление сессии
        active_sessions[session_id]["status"] = "completed"
        active_sessions[session_id]["results"] = result
        active_sessions[session_id]["completed_at"] = datetime.now().isoformat()
        
        logger.info(f"Обработка завершена для сессии {session_id}: успешно={result.get('successful', 0)}, ошибок={result.get('failed', 0)}")
        
        # Отправка финального уведомления
        await send_websocket_update(session_id, {
            "type": "completed",
            "data": result
        })
    
    except Exception as e:
        # Обработка ошибки
        logger.error(f"Ошибка при обработке сессии {session_id}: {e}", exc_info=True)
        active_sessions[session_id]["status"] = "failed"
        active_sessions[session_id]["error"] = str(e)
        
        await send_websocket_update(session_id, {
            "type": "error",
            "data": {
                "error": str(e)
            }
        })


async def send_websocket_update(session_id: str, message: Dict[str, Any]):
    """
    Отправка обновления через WebSocket
    """
    if session_id in websocket_connections:
        try:
            await websocket_connections[session_id].send_json(message)
        except Exception as e:
            logger.warning(f"Ошибка отправки WebSocket для сессии {session_id}: {e}")


# Получение статуса сессии
@app.get("/api/session/{session_id}/status")
async def get_session_status(session_id: str):
    """
    Получение статуса обработки
    """
    if session_id not in active_sessions:
        raise HTTPException(status_code=404, detail="Сессия не найдена")
    
    session = active_sessions[session_id]
    
    return {
        "session_id": session_id,
        "status": session["status"],
        "started_at": session.get("started_at"),
        "completed_at": session.get("completed_at"),
        "results": session.get("results")
    }


# Скачивание результата
@app.get("/api/download/{filename}")
async def download_file(filename: str):
    """
    Скачивание обработанного файла
    """
    # Поиск файла в uploads и backups
    for directory in [UPLOADS_DIR, BACKUPS_DIR]:
        filepath = os.path.join(directory, filename)
        if os.path.exists(filepath):
            return FileResponse(
                filepath,
                media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                filename=filename
            )
    
    raise HTTPException(status_code=404, detail="Файл не найден")


# WebSocket для real-time обновлений
@app.websocket("/ws/{session_id}")
async def websocket_endpoint(websocket: WebSocket, session_id: str):
    """
    WebSocket соединение для real-time обновлений
    """
    await websocket.accept()
    websocket_connections[session_id] = websocket
    
    try:
        while True:
            # Ожидание сообщений от клиента (ping/pong)
            data = await websocket.receive_text()
            
            if data == "ping":
                await websocket.send_text("pong")
    
    except WebSocketDisconnect:
        logger.info(f"WebSocket отключен: {session_id}")
        if session_id in websocket_connections:
            del websocket_connections[session_id]


# Проверка файла на наличие инструкций
@app.post("/api/check-instructions")
async def check_instructions(filename: str):
    """
    Проверка файла на наличие инструкций изменений
    """
    try:
        if not filename:
            raise HTTPException(status_code=400, detail="Необходимо указать filename")
        
        file_path = os.path.join(UPLOADS_DIR, filename)
        if not os.path.exists(file_path):
            raise HTTPException(status_code=404, detail=f"Файл {filename} не найден")
        
        logger.info(f"Проверка файла {filename} на наличие инструкций")
        
        # Извлекаем текст из файла
        try:
            changes_text = await mcp_client.get_document_text(file_path)
        except Exception as e:
            logger.error(f"Ошибка извлечения текста из файла {filename}: {e}", exc_info=True)
            raise HTTPException(
                status_code=500, 
                detail=f"Не удалось извлечь текст из файла: {str(e)}"
            )
        
        # Распознавание изменений с помощью LLM
        try:
            all_changes = await document_agent._parse_changes_with_llm(changes_text, initial_changes=[])
            # Нумерация изменений
            for idx, change in enumerate(all_changes, start=1):
                change["change_id"] = f"CHG-{idx:03d}"
        except Exception as e:
            logger.warning(f"Ошибка LLM анализа для файла {filename}: {e}", exc_info=True)
            # Если LLM не сработал, возвращаем пустой список
            all_changes = []
        
        # Формируем детальный отчет
        report = {
            "filename": filename,
            "file_size": len(changes_text),
            "total_changes": len(all_changes),
            "parser_changes": 0,  # Быстрый парсер отключен
            "llm_changes": len(all_changes),
            "changes": all_changes,
            "summary": {
                "by_operation": {},
                "mass_replacements": [],
                "point_changes": [],
                "deletions": [],
                "insertions": []
            }
        }
        
        # Группируем по типам операций
        for change in all_changes:
            op = change.get("operation", "UNKNOWN")
            report["summary"]["by_operation"][op] = report["summary"]["by_operation"].get(op, 0) + 1
            
            if op == "REPLACE_TEXT" and change.get("target", {}).get("replace_all"):
                report["summary"]["mass_replacements"].append({
                    "old": change.get("target", {}).get("text", ""),
                    "new": change.get("payload", {}).get("new_text", "")
                })
            elif op == "REPLACE_POINT_TEXT":
                report["summary"]["point_changes"].append({
                    "point": change.get("target", {}).get("text", ""),
                    "description": change.get("description", "")
                })
            elif op == "DELETE_PARAGRAPH":
                report["summary"]["deletions"].append({
                    "target": change.get("target", {}).get("text", ""),
                    "description": change.get("description", "")
                })
            elif op in ["INSERT_PARAGRAPH", "INSERT_SECTION"]:
                report["summary"]["insertions"].append({
                    "description": change.get("description", ""),
                    "operation": op
                })
        
        return report
    
    except Exception as e:
        logger.error(f"Ошибка проверки инструкций: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


# Экспорт результатов проверки в текстовый файл
@app.get("/api/export-check-results")
async def export_check_results(filename: str):
    """
    Экспорт результатов проверки в текстовый файл
    """
    try:
        if not filename:
            raise HTTPException(status_code=400, detail="Необходимо указать filename")
        
        # Повторно проверяем файл (можно кэшировать, но для простоты делаем заново)
        file_path = os.path.join(UPLOADS_DIR, filename)
        if not os.path.exists(file_path):
            raise HTTPException(status_code=404, detail=f"Файл {filename} не найден")
        
        changes_text = await mcp_client.get_document_text(file_path)
        # Распознавание изменений с помощью LLM
        all_changes = await document_agent._parse_changes_with_llm(changes_text, initial_changes=[])
        # Нумерация изменений
        for idx, change in enumerate(all_changes, start=1):
            change["change_id"] = f"CHG-{idx:03d}"
        
        # Формируем текстовый отчет
        report_lines = []
        report_lines.append("=" * 80)
        report_lines.append(f"ОТЧЕТ О ПРОВЕРКЕ ФАЙЛА НА НАЛИЧИЕ ИНСТРУКЦИЙ")
        report_lines.append("=" * 80)
        report_lines.append(f"Файл: {filename}")
        report_lines.append(f"Дата проверки: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        report_lines.append(f"Размер файла: {len(changes_text)} символов")
        report_lines.append("")
        report_lines.append(f"ИТОГО НАЙДЕНО ИНСТРУКЦИЙ: {len(all_changes)}")
        report_lines.append(f"  - Распознано парсером: {len(parser_changes)}")
        report_lines.append(f"  - Распознано LLM: {len(llm_changes)}")
        report_lines.append("")
        
        # Группировка по типам
        by_operation = {}
        for change in all_changes:
            op = change.get("operation", "UNKNOWN")
            by_operation[op] = by_operation.get(op, 0) + 1
        
        report_lines.append("РАСПРЕДЕЛЕНИЕ ПО ТИПАМ ОПЕРАЦИЙ:")
        for op, count in sorted(by_operation.items()):
            report_lines.append(f"  - {op}: {count}")
        report_lines.append("")
        
        # Массовые замены
        mass_replacements = [
            c for c in all_changes 
            if c.get("operation") == "REPLACE_TEXT" and c.get("target", {}).get("replace_all")
        ]
        if mass_replacements:
            report_lines.append("МАССОВЫЕ ЗАМЕНЫ:")
            for change in mass_replacements:
                target = change.get("target", {})
                payload = change.get("payload", {})
                report_lines.append(f"  - '{target.get('text', '')}' → '{payload.get('new_text', '')}'")
            report_lines.append("")
        
        # Детальный список всех изменений
        report_lines.append("ДЕТАЛЬНЫЙ СПИСОК ИЗМЕНЕНИЙ:")
        report_lines.append("-" * 80)
        for idx, change in enumerate(all_changes, 1):
            report_lines.append(f"\n{idx}. {change.get('change_id', 'N/A')}: {change.get('operation', 'UNKNOWN')}")
            report_lines.append(f"   Описание: {change.get('description', 'Нет описания')}")
            
            if change.get("operation") == "REPLACE_TEXT":
                target = change.get("target", {})
                payload = change.get("payload", {})
                report_lines.append(f"   Ищем: '{target.get('text', '')}'")
                report_lines.append(f"   Заменяем на: '{payload.get('new_text', '')}'")
                if target.get("replace_all"):
                    report_lines.append(f"   Тип: МАССОВАЯ ЗАМЕНА")
            
            elif change.get("operation") == "DELETE_PARAGRAPH":
                target = change.get("target", {})
                report_lines.append(f"   Удаляем: '{target.get('text', '')}'")
            
            elif change.get("operation") == "REPLACE_POINT_TEXT":
                target = change.get("target", {})
                payload = change.get("payload", {})
                report_lines.append(f"   Пункт: '{target.get('text', '')}'")
                new_text = payload.get("new_text", "")
                if len(new_text) > 100:
                    new_text = new_text[:100] + "..."
                report_lines.append(f"   Новый текст: {new_text}")
            
            elif change.get("operation") == "INSERT_PARAGRAPH":
                target = change.get("target", {})
                payload = change.get("payload", {})
                report_lines.append(f"   После: '{target.get('after_text', '')}'")
                report_lines.append(f"   Вставляем: '{payload.get('text', '')[:100]}...'")
        
        report_lines.append("")
        report_lines.append("=" * 80)
        report_lines.append("Конец отчета")
        
        # Сохраняем в файл
        report_text = "\n".join(report_lines)
        report_filename = f"{os.path.splitext(filename)[0]}_check_report.txt"
        report_path = os.path.join(OUTPUTS_DIR, report_filename)
        
        with open(report_path, 'w', encoding='utf-8') as f:
            f.write(report_text)
        
        return FileResponse(
            report_path,
            media_type='text/plain; charset=utf-8',
            filename=report_filename,
            headers={"Content-Disposition": f"attachment; filename={report_filename}"}
        )
    
    except Exception as e:
        logger.error(f"Ошибка экспорта результатов: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


# Список доступных файлов
@app.get("/api/files")
async def list_files():
    """
    Список загруженных файлов
    """
    files = {
        "uploads": [],
        "outputs": [],
        "backups": []
    }
    
    for directory, key in [
        (UPLOADS_DIR, "uploads"),
        (OUTPUTS_DIR, "outputs"),
        (BACKUPS_DIR, "backups")
    ]:
        if os.path.exists(directory):
            files[key] = [
                f for f in os.listdir(directory)
                if f.endswith('.docx')
            ]
    
    return files


if __name__ == "__main__":
    uvicorn.run(
        "app:app",
        host="0.0.0.0",
        port=8000,
        reload=True
    )
