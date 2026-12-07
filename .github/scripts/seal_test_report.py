#!/usr/bin/env python3
# Summarises the surefire XML reports of a build: total/passed/failed/skipped counts and every
# skipped test grouped by its reason. JUnit assumptions (assumeTrue/assumeFalse/assumeThat) carry
# no message, so for those the reason is recovered from the assumption statement in the test source.
import collections
import functools
import glob
import os
import re
import sys
import xml.etree.ElementTree as ET

OPAQUE = re.compile(r'^(org\.opentest4j\.TestAbortedException: ?(Assumption failed: assumption is not (true|false)|Not expected)?\s*|no reason given by runner)$')
CLASS_DECL = re.compile(r'\bclass\s+(\w+)(?:<[^{]*?>)?\s+extends\s+(\w+)')
ASSUME = re.compile(r'(?:Assumptions\.)?assume(?:True|False|That)\s*\(')

index = collections.defaultdict(list)
for path in glob.glob('**/src/**/*.java', recursive=True):
    if '/target/' not in path:
        index[os.path.basename(path)[:-5]].append(path)
_src = {}


def source(cls):
    if cls not in _src:
        _src[cls] = ''.join(open(p, encoding='utf-8', errors='replace').read() for p in index.get(cls, []))
    return _src[cls]


@functools.lru_cache(maxsize=None)
def chain(cls):
    seen = []
    while cls and cls not in seen and len(seen) < 6:
        seen.append(cls)
        m = re.search(r'\bclass\s+' + re.escape(cls) + r'\b(?:<[^{]*?>)?\s+extends\s+(\w+)', source(cls))
        cls = m.group(1) if m else None
    return tuple(seen)


def body_after(text, start):
    depth, i, opened = 0, text.find('{', start), False
    if i < 0:
        return ''
    j = i
    while j < len(text):
        if text[j] == '{':
            depth += 1
        elif text[j] == '}':
            depth -= 1
            if depth == 0:
                return text[i:j + 1]
        j += 1
    return text[i:]


def assumes_in(text):
    out = []
    for m in ASSUME.finditer(text):
        depth, j = 0, m.end() - 1
        while j < len(text):
            depth += text[j] == '('
            depth -= text[j] == ')'
            j += 1
            if depth == 0:
                break
        stmt = re.sub(r'\s+', ' ', text[m.start():j]).replace('Assumptions.', '')
        tail = text[j:j + 160].split(';')[0]
        out.append(stmt + re.sub(r'\s+', ' ', tail).strip())
    return out


@functools.lru_cache(maxsize=None)
def method_bodies(cls, name):
    out = []
    for c in chain(cls):
        text = source(c)
        for m in re.finditer(r'\b' + re.escape(name) + r'\s*\([^;{()]{0,300}\)\s*(?:throws[^;{]{0,200})?\{', text):
            out.append(body_after(text, m.end() - 1))
    if not out:
        # statically imported helper from another test class, e.g. OpenSslTestUtils.checkShouldUseKeyManagerFactory
        for c in chain(cls):
            for helper in re.findall(r'import\s+static\s+[\w.]*?\.(\w+)\.(?:' + re.escape(name) + r'|\*)\s*;', source(c)):
                if helper != cls:
                    out.extend(method_bodies(helper, name))
    return tuple(out)


def abort_comment(cls, msg):
    # the comment preceding `throw new TestAbortedException("<msg>")` explains why the test aborts
    for c in chain(cls):
        text = source(c)
        i = text.find('TestAbortedException("' + msg + '"')
        if i >= 0:
            lines = text[:i].splitlines()[:-1]
            comment = []
            while lines and lines[-1].strip().startswith('//'):
                comment.insert(0, lines.pop().strip().lstrip('/').strip())
            if comment:
                return ' '.join(comment)
    return ''


def assumes_deep(cls, bodies, depth=2):
    # assume statements in the given bodies, else in the helper methods they call
    found = []
    for b in bodies:
        found += assumes_in(b)
    if found or depth == 0:
        return found
    for b in bodies:
        for callee in sorted(set(re.findall(r'\b([a-z]\w+)\s*\(', b))):
            if callee in ('if', 'for', 'while', 'switch', 'catch', 'synchronized', 'return', 'assertTrue',
                          'assertEquals', 'assertThat', 'assertThrows', 'assertFalse', 'assertNotNull'):
                continue
            found += assumes_deep(cls, method_bodies(cls, callee), depth - 1)
    return found


@functools.lru_cache(maxsize=None)
def assumption_for(cls, method):
    found = []
    for c in chain(cls):
        text = source(c)
        bodies = [body_after(text, m.end()) for m in re.finditer(r'\bvoid\s+' + re.escape(method) + r'\s*\(', text)]
        found = assumes_deep(cls, bodies)
        if found:
            break
    if not found:
        for c in chain(cls):
            text = source(c)
            setups = [body_after(text, m.end()) for m in re.finditer(r'@(?:BeforeEach|BeforeAll|Before)\b[^{]*', text)]
            found += assumes_deep(cls, setups, 1)
    uniq = []
    for f in found:
        if f not in uniq:
            uniq.append(f)
    return '; '.join(uniq)


def reason_for(raw, cls, name):
    raw = raw.strip()
    m = re.match(r'^org\.opentest4j\.TestAbortedException: (?!Assumption failed)(.+)$', raw)
    if m:
        why = abort_comment(cls, m.group(1).strip())
        if why:
            return ('aborted (%s): %s' % (m.group(1).strip(), why))[:230]
    if OPAQUE.match(raw):
        a = assumption_for(cls, name.split('(')[0].split('[')[0])
        return ('assumption not met: ' + a)[:230] if a else 'assumption not met (no assume statement found in %s)' % cls
    if re.search(r'is @Disabled$', raw) or (raw.startswith('public void ') and '@Disabled' not in raw):
        return '@Disabled in upstream source (no reason string)'
    return re.sub(r'^org\.opentest4j\.TestAbortedException: (Assumption failed: )?', 'assumption not met: ', raw)[:230]


def main():
    total = fail = err = skip = 0
    by_reason = collections.OrderedDict()
    for f in sorted(glob.glob('**/target/surefire-reports/TEST-*.xml', recursive=True)):
        r = ET.parse(f).getroot()
        total += int(r.get('tests', 0))
        fail += int(r.get('failures', 0))
        err += int(r.get('errors', 0))
        skip += int(r.get('skipped', 0))
        for tc in r.iter('testcase'):
            s = tc.find('skipped')
            if s is None:
                continue
            cls = tc.get('classname', '').rsplit('.', 1)[-1]
            msg = (s.get('message') or (s.text or '')).strip().splitlines()
            reason = reason_for(msg[0] if msg else 'no reason given by runner', cls, tc.get('name', ''))
            by_reason.setdefault(reason, collections.Counter())[cls] += 1
    print('SKIPPED TESTS BY REASON (%d reasons; per test class: number of skipped methods/parameter sets):' % len(by_reason))
    for reason, classes in sorted(by_reason.items(), key=lambda kv: -sum(kv[1].values())):
        listing = ', '.join('%s(%d)' % kv for kv in sorted(classes.items()))
        if len(listing) > 360:
            listing = listing[:360].rsplit(', ', 1)[0] + ', ... (%d classes)' % len(classes)
        print('  SKIPPED [%d] %s :: %s' % (sum(classes.values()), reason, listing))
    if any('OpenSsl' in r for r in by_reason):
        print('NOTE: OpenSsl.* capability assumptions follow from the netty-tcnative flavour this leg loads: the dynamic '
              'linux-x86_64-fedora build against the CentOS 6 system OpenSSL in the docker leg; the full OpenSSL/BoringSSL '
              'SSLEngine suites run in the linux-x86_64-java11-boringssl-handler leg (-Pboringssl).')
    if any('Conscrypt' in r or 'Accp' in r for r in by_reason):
        print('NOTE: Conscrypt (conscrypt-openjdk-uber 2.5.2) and Amazon Corretto Crypto Provider 2.4.1 natives need GLIBC_2.16; '
              'the CentOS 6 image has glibc 2.12, so those suites run only in the host-runner linux-x86_64-java11-boringssl-handler leg.')
    print('TOTAL TESTS: run=%d passed=%d failures=%d errors=%d skipped=%d' % (total, total - fail - err - skip, fail, err, skip))
    return 0


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--resolve':
        for line in sys.stdin:
            raw, name = line.rstrip('\n').split('\t')
            if '#' not in name:
                continue
            cls, meth = name.split('#', 1)
            print(reason_for(raw, cls, meth) + '\t' + cls)
    else:
        sys.exit(main())
