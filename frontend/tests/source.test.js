// What the pages are not allowed to contain. They run under a policy that allows this origin
// and nothing else, and they show what agents and suppliers wrote.

import assert from 'node:assert/strict'
import { readdirSync, readFileSync } from 'node:fs'
import { test } from 'node:test'
import { JSDOM } from 'jsdom'

const here = new URL('../', import.meta.url)
const files = (ending) => readdirSync(here).filter((name) => name.endsWith(ending))
const read = (name) => readFileSync(new URL(name, here), 'utf8')

// Everything in a browser that reads a string as markup or as code.
const READS_MARKUP = new RegExp(['innerHTML', 'outerHTML', 'insertAdjacentHTML', 'document\\.write',
  'setHTML', 'parseFromString', 'createContextualFragment', 'srcdoc', '\\beval\\b',
  'new Function', 'javascript:'].join('|'))

test('no script here can read a string as markup', () => {
  assert.ok(files('.js').length > 5, 'the scripts have moved')
  for (const name of files('.js')) {
    assert.equal(read(name).match(READS_MARKUP)?.[0], undefined, name)
  }
})

for (const name of files('.html')) {
  test(`${name} runs under the policy`, () => {
    const { document } = new JSDOM(read(name)).window
    const all = [...document.querySelectorAll('*')]
    assert.equal(document.querySelectorAll('style, iframe, object, embed, base').length, 0)
    for (const script of document.scripts) {
      assert.ok(script.getAttribute('src')?.startsWith('/'), 'a script from here')
      assert.equal(script.textContent, '')
    }
    for (const element of all) {
      for (const { name: attribute, value } of element.attributes) {
        assert.ok(attribute !== 'style' && !attribute.startsWith('on'),
          `${attribute} on ${element.tagName}`)
        if (attribute === 'src' || (attribute === 'href' && element.tagName === 'LINK')) {
          assert.match(value, /^\/(?!\/)/, 'from this origin, and not inline')
        }
      }
    }
  })
}

test('the styles load nothing from anywhere else', () => {
  for (const name of files('.css')) {
    const loads = read(name).matchAll(/(?:url\(|@import\s+(?!url))\s*['"]?([^'")\s]+)/g)
    for (const [, where] of loads) {
      assert.match(where, /^(\.\/|\/|@fontsource\/)/, `${name} loads ${where}`)
    }
  }
})

test('there are no em dashes on the page or in the text beside it', () => {
  for (const name of [...files('.js'), ...files('.html'), ...files('.css')]) {
    assert.equal(read(name).match(/.{0,30}(\u2014|&mdash;)/)?.[0], undefined, name)
  }
})

test('every field has a label', () => {
  for (const name of files('.html')) {
    const { document } = new JSDOM(read(name)).window
    for (const field of document.querySelectorAll('input, textarea, select')) {
      assert.ok(field.labels?.length, `${name}: ${field.id || field.name}`)
    }
  }
})
