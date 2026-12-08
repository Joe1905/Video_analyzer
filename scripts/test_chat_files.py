"""Offline checks for existing document storage and history downloads."""
import base64
import io
from pathlib import Path
import tempfile
from unittest.mock import Mock, patch
import zipfile

import web_app
from chat_files import MAX_FILE_BYTES, save_document
from chat_session import Message


def office_file(member):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        archive.writestr(member, '<root/>')
    return stream.getvalue()


def test_uploads_and_history():
    fixtures = {'.md': '# 测试\n金额 42'.encode(), '.txt': b'hello', '.csv': b'name,value\na,42',
                '.pdf': b'%PDF-1.4\nfixture', '.docx': office_file('word/document.xml'),
                '.xlsx': office_file('xl/workbook.xml')}
    with tempfile.TemporaryDirectory() as directory, patch('web_app.CHAT_ATTACHMENT_DIR', Path(directory)):
        raw = [{'name': '测试' + suffix, 'dataUrl': 'data:application/octet-stream;base64,' + base64.b64encode(data).decode()}
               for suffix, data in fixtures.items()]
        files = web_app.process_chat_attachments(raw, '')
        assert len(files) == 6 and all(f['kind'] == 'file' for f in files)
        assert all(web_app.chat_attachment_path(f['id']).read_bytes() == data for f, data in zip(files, fixtures.values()))
        messages = [Message(id='u', role='user', content='分析附件', attachments=files),
                    Message(id='next', role='user', content='继续')]
        history, _ = web_app.build_chat_history_context(messages, 'pending')
        assert history[0]['content'] == '分析附件'
        assert web_app.chat_attachment_path('../escape') is None
        for name, data in [('fake.docx', b'not zip'), ('script.exe', b'MZ'), ('bad.pdf', b'text'), ('large.txt', b'a' * (MAX_FILE_BYTES + 1))]:
            try:
                save_document(Path(directory), name, data)
                raise AssertionError('invalid document accepted')
            except ValueError:
                pass
        handler = Mock()
        handler.wfile = io.BytesIO()
        web_app.Handler.serve_chat_attachment(handler, files[0]['id'])
        assert handler.wfile.getvalue() == fixtures['.md']
        headers = dict(call.args for call in handler.send_header.call_args_list)
        assert headers['Content-Disposition'].startswith("attachment; filename*=UTF-8''")
        assert headers['X-Content-Type-Options'] == 'nosniff'


if __name__ == '__main__':
    test_uploads_and_history()
    print('chat file tests passed')
