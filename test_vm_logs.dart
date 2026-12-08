import 'dart:convert';
import 'dart:io';

Future<void> main() async {
  final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
  server.listen((request) async {
    final socket = await WebSocketTransformer.upgrade(request);
    var remaining = 3;

    void notify(String stream, List<int> bytes) {
      socket.add(
        jsonEncode({
          'method': 'streamNotify',
          'params': {
            'streamId': stream,
            'event': {'bytes': base64Encode(bytes)},
          },
        }),
      );
    }

    await for (final data in socket) {
      final request = jsonDecode(data as String) as Map<String, dynamic>;
      socket.add(jsonEncode({'id': request['id'], 'result': {}}));
      if (--remaining != 0) continue;

      // Flutter sends the text and its newline in separate VM events.
      notify('Stdout', utf8.encode('flutter: top'));
      notify('Stdout', [10]);
      final box = utf8.encode('│');
      notify('Stdout', box.take(1).toList());
      notify('Stderr', utf8.encode('warning\r'));
      notify('Stdout', [...box.skip(1), 10, 10]);
      notify('Stderr', [10]);
      notify('Stdout', utf8.encode('last line'));
      await socket.close();
    }
  });

  try {
    final helper = Platform.script.resolve('vm_logs.dart').toFilePath();
    final process = await Process.start(Platform.resolvedExecutable, [helper]);
    final output = process.stdout
        .transform(utf8.decoder)
        .transform(const LineSplitter())
        .toList();
    final errors = process.stderr.transform(utf8.decoder).join();
    process.stdin.writeln('ws://127.0.0.1:${server.port}/ws');
    await process.stdin.close();

    if (await process.exitCode != 0) throw StateError(await errors);
    final lines = await output;
    final expected = [
      'ready',
      '{"text":"flutter: top","error":false}',
      '{"text":"warning","error":true}',
      '{"text":"│","error":false}',
      '{"text":"","error":false}',
      '{"text":"last line","error":false}',
    ];
    if (jsonEncode(lines) != jsonEncode(expected)) {
      throw StateError('Unexpected log output: $lines');
    }
  } finally {
    await server.close(force: true);
  }
}
