import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import {
    existsSync, lstatSync, mkdirSync, mkdtempSync, readFileSync,
    renameSync, rmSync, symlinkSync, writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { runInNewContext } from 'node:vm';

const builder = fileURLToPath(new URL('../scripts/build_affinity_proxy.mjs', import.meta.url));
const affinity = fileURLToPath(new URL('../orchestra/account_affinity.mjs', import.meta.url));

// 只从本仓构建器的补丁声明生成最小文本夹具；不读取或执行任何已安装代理源码。
// 这些文件不代表完整上游实现，测试仅覆盖构建器的文件保护和补丁写入出口。
const program = readFileSync(builder, 'utf8');
const begin = program.indexOf("patch('src/server.js'");
const end = program.indexOf('mkdirSync(target,', begin);
assert.ok(begin >= 0 && end > begin);
const anchors = new Map();
runInNewContext(program.slice(begin, end), {
    patch(path, oldText, newText) {
        const list = anchors.get(path) ?? [];
        list.push({ oldText, newText });
        anchors.set(path, list);
    },
}, { timeout: 1000 });

function fixture(run) {
    const root = mkdtempSync(join(tmpdir(), 'gw-affinity-build-'));
    const source = join(root, 'source');
    const target = join(root, 'output');
    mkdirSync(source);
    writeFileSync(join(source, 'package.json'), JSON.stringify({ name: 'antigravity-claude-proxy', version: '2.9.1' }));
    for (const [path, edits] of anchors) {
        const file = join(source, path);
        mkdirSync(dirname(file), { recursive: true });
        writeFileSync(file, edits.map(edit => edit.oldText).join('\n'));
    }
    const invoke = () => spawnSync(process.execPath, [builder, source, target], {
        encoding: 'utf8', timeout: 5000,
    });
    try {
        run({ root, source, target, invoke });
    } finally {
        rmSync(root, { recursive: true, force: true });
    }
}

function snapshot(source) {
    return new Map([...anchors.keys(), 'package.json'].map(path => [path, readFileSync(join(source, path))]));
}

function assertUnchanged(source, before) {
    for (const [path, bytes] of before) assert.ok(readFileSync(join(source, path)).equals(bytes), `${path} 源字节发生改变`);
}

test('普通合成包只向全新副本写补丁，源文件保持原样', () => fixture(({ source, target, invoke }) => {
    const before = snapshot(source);
    const result = invoke();
    assert.equal(result.status, 0, result.stderr);
    assertUnchanged(source, before);
    for (const [path, edits] of anchors) {
        let expected = before.get(path).toString();
        for (const { oldText, newText } of edits) expected = expected.replace(oldText, newText);
        assert.equal(readFileSync(join(target, path), 'utf8'), expected);
    }
    assert.deepEqual(readFileSync(join(target, 'src/account_affinity.mjs')), readFileSync(affinity));
}));

for (const path of ['src/server.js', 'src', 'src/account-manager']) {
    test(`补丁路径 ${path} 含符号链接时拒绝，不能穿透副本改写源`, () => fixture(({ root, source, target, invoke }) => {
        const file = join(source, path);
        const outside = join(root, 'linked-original');
        renameSync(file, outside);
        symlinkSync(outside, file);
        const before = snapshot(source);
        const result = invoke();
        assertUnchanged(source, before);
        assert.ok(lstatSync(file).isSymbolicLink());
        assert.notEqual(result.status, 0);
        assert.match(result.stderr, /symbolic link/i);
        assert.equal(existsSync(target), false);
    }));
}

for (const dangling of [false, true]) {
    test(`待注入模块的${dangling ? '悬空' : '有效'}链接不能指向构建目录外`, () => fixture(({ root, source, target, invoke }) => {
        const outside = join(root, 'outside-module.mjs');
        if (!dangling) writeFileSync(outside, '外部源文件必须保留\n');
        symlinkSync(outside, join(source, 'src/account_affinity.mjs'));
        const before = snapshot(source);
        const result = invoke();
        if (dangling) assert.equal(existsSync(outside), false);
        else assert.equal(readFileSync(outside, 'utf8'), '外部源文件必须保留\n');
        assertUnchanged(source, before);
        // cpSync 注入模块会替换目标链接，本来就不会像 writeFileSync 那样写穿。
        assert.equal(result.status, 0, result.stderr);
        assert.equal(lstatSync(join(target, 'src/account_affinity.mjs')).isSymbolicLink(), false);
        assert.deepEqual(readFileSync(join(target, 'src/account_affinity.mjs')), readFileSync(affinity));
    }));
}

test('已有目标目录不被覆盖', () => fixture(({ source, target, invoke }) => {
    mkdirSync(target);
    writeFileSync(join(target, 'sentinel'), '已有未交付成果');
    const before = snapshot(source);
    const result = invoke();
    assert.notEqual(result.status, 0);
    assert.equal(readFileSync(join(target, 'sentinel'), 'utf8'), '已有未交付成果');
    assertUnchanged(source, before);
}));

test('补丁锚点不匹配时不创建半成品目录', () => fixture(({ source, target, invoke }) => {
    writeFileSync(join(source, 'src/server.js'), '不支持的上游版本内容\n');
    const before = snapshot(source);
    const result = invoke();
    assert.notEqual(result.status, 0);
    assert.match(result.stderr, /Unexpected proxy source/);
    assert.equal(existsSync(target), false);
    assertUnchanged(source, before);
}));
