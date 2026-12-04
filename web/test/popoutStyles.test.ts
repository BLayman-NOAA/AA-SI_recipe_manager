import { afterEach, describe, expect, it } from 'vitest';
import { inlineLinkedStyles } from '../src/shell/dock';

const MAIN = 'http://localhost/assets/main-old.css';
const FONTS = 'https://fonts.example/css';

/** A stylesheet as the page lists it, or one of another origin when `rules` is null. */
function sheet(href: string | null, rules: string[] | null): CSSStyleSheet {
  return {
    href,
    get cssRules() {
      if (!rules) throw new DOMException('Not allowed', 'SecurityError');
      return rules.map((cssText) => ({ cssText }));
    },
  } as unknown as CSSStyleSheet;
}

const page = (...sheets: CSSStyleSheet[]) => ({ styleSheets: sheets as unknown as StyleSheetList });

describe('inlineLinkedStyles', () => {
  let frame: HTMLIFrameElement;

  /** A popout window whose head holds what dockview copied: links, then a style. */
  function popout(...hrefs: string[]): Window {
    frame = document.createElement('iframe');
    document.body.append(frame);
    const target = frame.contentWindow!;
    for (const href of hrefs) {
      const link = target.document.createElement('link');
      link.rel = 'stylesheet';
      link.href = href;
      target.document.head.append(link);
    }
    const style = target.document.createElement('style');
    style.textContent = '.egl-panel { color: red; }';
    target.document.head.append(style);
    return target;
  }

  afterEach(() => frame.remove());

  it("replaces a copied link with the page's loaded rules, in its place", () => {
    const target = popout(MAIN);
    inlineLinkedStyles(target, page(sheet(null, ['.inline { }']), sheet(MAIN, ['body { margin: 0px; }', '.rc-row { display: flex; }'])));
    const head = Array.from(target.document.head.children);
    expect(head.map((element) => element.tagName)).toEqual(['STYLE', 'STYLE']);
    expect(head[0].textContent).toBe('body { margin: 0px; }\n.rc-row { display: flex; }');
    expect(head[1].textContent).toBe('.egl-panel { color: red; }');
  });

  it('keeps one copy when the link was copied twice', () => {
    const target = popout(MAIN, MAIN);
    inlineLinkedStyles(target, page(sheet(MAIN, ['body { margin: 0px; }'])));
    expect(target.document.querySelectorAll('link')).toHaveLength(0);
    expect(target.document.querySelectorAll('style')).toHaveLength(2);
  });

  it('leaves the link of a sheet it cannot read', () => {
    const target = popout(FONTS, MAIN);
    inlineLinkedStyles(target, page(sheet(FONTS, null), sheet(MAIN, ['body { margin: 0px; }'])));
    const head = Array.from(target.document.head.children);
    expect(head.map((element) => element.tagName)).toEqual(['LINK', 'STYLE', 'STYLE']);
    expect((head[0] as HTMLLinkElement).href).toBe(FONTS);
  });
});
