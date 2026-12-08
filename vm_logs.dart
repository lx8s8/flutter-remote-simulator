import 'dart:async';
import 'dart:convert';
import 'dart:io';

const streams = ['Stdout', 'Stderr', 'Logging'];

void emit(String text, {required bool error}) {
  final lines = const LineSplitter().convert(text);
  for (final line in lines.isEmpty ? [''] : lines) {
    stdout.writeln(jsonEncode({'text': line, 'error': error}));
  }
}

Future<void> main() async {
  final uri = stdin.readLineSync();
  if (uri == null) return;
  final socket = await WebSocket.connect(uri);
  final pending = <int>{};
  var stdoutSubscribed = false;
  final early = <Map<String, dynamic>>[];

  void relay(Map<String, dynamic> params) {
    final event = params['event'] as Map<String, dynamic>;
    switch (params['streamId']) {
      case 'Stdout':
      case 'Stderr':
        final bytes = event['bytes'] as String?;
        if (bytes != null) {
          emit(
            utf8.decode(base64.decode(bytes), allowMalformed: true),
            error: params['streamId'] == 'Stderr',
          );
        }
      case 'Logging':
        final record = event['logRecord'] as Map<String, dynamic>;
        final message = record['message'] as Map<String, dynamic>?;
        final text = message?['valueAsString'] as String?;
        if (text != null) {
          final level = int.tryParse('${record['level']}') ?? 0;
          emit(text, error: level >= 1000);
        }
    }
  }

  for (final (index, stream) in streams.indexed) {
    pending.add(index);
    socket.add(
      jsonEncode({
        'jsonrpc': '2.0',
        'id': index,
        'method': 'streamListen',
        'params': {'streamId': stream},
      }),
    );
  }

  await for (final data in socket) {
    final message = jsonDecode(data as String) as Map<String, dynamic>;
    if (message['method'] == 'streamNotify') {
      final params = message['params'] as Map<String, dynamic>;
      if (pending.isEmpty) {
        relay(params);
      } else if (early.length < 1000) {
        early.add(params);
      }
    } else if (pending.remove(message['id'])) {
      if (message['id'] == 0) stdoutSubscribed = !message.containsKey('error');
      if (pending.isNotEmpty) continue;
      if (!stdoutSubscribed) {
        await socket.close();
        return;
      }
      stdout.writeln('ready');
      for (final params in early) {
        relay(params);
      }
      early.clear();
      await stdout.flush();
    }
  }
}
