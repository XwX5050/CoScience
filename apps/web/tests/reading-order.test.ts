import { describe, expect, it } from "vitest";
import golden from "../../../fixtures/expected/parsing_compat_golden.json";
import { arrangeReadingPages } from "../src/features/pdf/readingOrder";

const block = (id: string, text: string, section: string | null = null) => ({ id, text, section });

describe("出版与作者信息归末", () => {
  it("移动显式字段及首页后续行，不移动正文中的相同词语", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("title", "论文标题"),
          block("fund", "基金项目：国家自然科学基金（12345678）"),
          block("fund-more", "福建省自然科学基金（2023J0001）"),
          block("abstract", "摘要：本文研究反馈对学习的影响。"),
          block("body", "基金资助机构在正文中承担的是研究对象角色。"),
        ],
      },
      {
        pageIndex: 1,
        blocks: [
          block("class", "中图分类号：G434 文献标识码：A"),
          block("received", "Received October 28, 2013; Accepted January 14, 2014"),
          block("next", "研究方法：参与者为九十六名儿童。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund", "fund-more", "class", "received"]);
    expect(result.bodyPages.flatMap((page) => page.blocks.map((item) => item.id))).toEqual(["title", "abstract", "body", "next"]);
    expect(result.auxiliary.map((entry) => entry.pageIndex)).toEqual([0, 0, 1, 1]);
  });

  it("识别 OCR 空格、作者简介和审稿日期，保留普通研究段落", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("bio", "作 者 简 介 ： 张三，教授。"),
          block("date", "收稿日期：2025-01-01；修回日期：2025-02-01"),
          block("research", "作者简介理论在相关研究中被讨论。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["bio", "date"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["research"]);
  });

  it("识别中图/中国分类号、文献标识码、文章编号、审稿与录用日期和常见英文字段", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("cn-class", "中国分类号：G40-01"),
          block("cn-code", "文献标识码：A"),
          block("cn-article", "文章编号：1000-1234（2025）01-0001-08"),
          block("reviewed", "审稿日期：2024-12-01"),
          block("accepted-cn", "录用日期：2025-01-10"),
          block("funding", "Funding: National Natural Science Foundation of China"),
          block("bio-en", "Author biography: Zhang San is a professor."),
          block("revised", "Revised: 2025-02-03"),
          block("introduction", "引言：反馈是学习研究的重要主题。"),
          block("funding-in-body", "基金项目在正文中也可以指资助机构。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual([
      "cn-class",
      "cn-code",
      "cn-article",
      "reviewed",
      "accepted-cn",
      "funding",
      "bio-en",
      "revised",
    ]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["introduction", "funding-in-body"]);
  });

  it("首页续行只在摘要或正文开始前归末", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("fund", "基金项目：国家自然科学基金"),
          block("fund-line", "国家自然科学基金（2023J0001）"),
          block("abstract", "ABSTRACT: Feedback supports learning."),
          block("body-line", "国家自然科学基金支持了本研究的数据收集。"),
          block("next", "Key words: feedback; learning"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund", "fund-line"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["abstract", "body-line", "next"]);
  });

  it("OCR 分隔的字段与摘要标题同样生效，并结束首页续行", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("fund", "基 金 项 目：国家自然科学基金"),
          block("fund-line", "国 家 自 然 科 学 基 金 资 助"),
          block("abstract", "摘 要：本研究由国家自然科学基金资助。"),
          block("after", "国 家 自 然 科 学 基 金 也 在正文中被讨论。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund", "fund-line"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["abstract", "after"]);
  });

  it("首页摘要开始后，显式基金字段不会重新开启续行", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("abstract", "摘要：本文研究反馈对学习的影响。"),
          block("body-1", "正文第一段介绍研究背景。"),
          block("fund", "基金项目：国家自然科学基金（12345678）"),
          block("body-2", "本研究以某大学课堂为样本。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["abstract", "body-1", "body-2"]);
  });

  it("编号引言标题会开启首页正文边界", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("heading", "1 引言"),
          block("fund", "基金项目：国家自然科学基金"),
          block("grant-line", "国家自然科学基金（2023J0001）"),
          block("body", "本研究以某大学课堂为样本。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["heading", "grant-line", "body"]);
  });

  it("中文序号引言标题会开启首页正文边界", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("heading", "一、引言"),
          block("fund", "基金项目：国家自然科学基金"),
          block("grant-line", "国家自然科学基金（2023J0001）"),
          block("body", "本研究以某大学课堂为样本。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["heading", "grant-line", "body"]);
  });

  it("无标题的正常研究段落会开启首页正文边界", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("body-1", "本研究采用问卷调查法，分析了课堂反馈对学生学习的影响。"),
          block("fund", "基金项目：国家自然科学基金"),
          block("grant-line", "国家自然科学基金（2023J0001）"),
          block("body-2", "本研究以某大学课堂为样本。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["body-1", "grant-line", "body-2"]);
  });

  it("非空 section 会开启首页正文边界", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("sectioned", "研究设计说明", "研究设计"),
          block("fund", "基金项目：国家自然科学基金"),
          block("grant-line", "国家自然科学基金（2023J0001）"),
          block("body", "本研究以某大学课堂为样本。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["sectioned", "grant-line", "body"]);
  });

  it("摘要前的批准号作为基金项目的合法续行归末", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("fund", "基金项目：国家自然科学基金"),
          block("approval", "批准号：20YJC880012"),
          block("abstract", "摘要：本文研究反馈对学习的影响。"),
          block("body", "正文第一段。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund", "approval"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["abstract", "body"]);
  });

  it("正文开始后的批准号不会被当作续行", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("abstract", "摘要：本文研究反馈对学习的影响。"),
          block("fund", "基金项目：国家自然科学基金"),
          block("approval", "批准号：20YJC880012"),
          block("body", "正文第一段。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["abstract", "approval", "body"]);
  });

  it("真实的 P3 混合 Funding 研究块留在正文且不被拆分", () => {
    interface GoldenBlock {
      block_no: number;
      evidence_id?: string;
      text: string;
      section: string | null;
    }
    const fixture = golden as unknown as {
      documents: Record<string, { pages: Array<{ blocks: GoldenBlock[] }> }>;
    };
    const page = fixture.documents["P3_deferred_feedback_category_learning.pdf"].pages[0];
    const blocks = page.blocks.map((block) => ({
      id: block.evidence_id ?? `block-${block.block_no}`,
      text: block.text,
      section: block.section,
    }));
    const mixed = blocks[14];
    expect(mixed.text.startsWith("Funding:")).toBe(true);
    expect(mixed.text.length).toBeGreaterThan(240);

    const result = arrangeReadingPages([{ pageIndex: 0, blocks }]);

    expect(result.auxiliary.map((entry) => entry.block.id)).not.toContain(mixed.id);
    const bodyBlock = result.bodyPages[0].blocks.find((block) => block.id === mixed.id);
    expect(bodyBlock).toBe(mixed);
    expect(bodyBlock?.text).toBe(mixed.text);
    expect(bodyBlock?.section).toBe("introduction");
  });

  it("长且多句的 Funding 混合块也留在正文", () => {
    const mixed = block(
      "fund",
      "Funding: Supported by the National Natural Science Foundation of China (12345). The results show a significant interaction between feedback condition and prior knowledge across both experiments.",
    );
    const result = arrangeReadingPages([{ pageIndex: 0, blocks: [mixed] }]);
    expect(result.auxiliary).toHaveLength(0);
    expect(result.bodyPages[0].blocks[0]).toBe(mixed);
  });

  it("合法短 Funding 与作者简介归末，英文 Funding/Author biography 需要冒号", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("abstract", "Abstract", "abstract"),
          block("fund", "Funding: Supported by the National Natural Science Foundation of China (12345)."),
          block("opportunities", "Funding opportunities are discussed in this study."),
          block("bio", "Author biography: Zhang San is a professor."),
          block("bio-body", "Author biography theory is discussed in this study."),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund", "bio"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["abstract", "opportunities", "bio-body"]);
  });

  it("长标题不会提前结束合法基金续行", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("long-title", "大学课堂中的反馈：一项基于多模态数据的长标题研究设计说明、理论框架、实证分析与课堂观察报告"),
          block("fund", "基金项目：国家自然科学基金"),
          block("grant-line", "国家自然科学基金（2023J0001）"),
          block("body", "本研究以某大学课堂为样本。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund", "grant-line"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["long-title", "body"]);
  });

  it("带 section 的辅助字段与续行仍可归末，不会提前结束续行", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          { id: "fund", text: "Funding: This work was supported by the National Natural Science Foundation of China.", section: "abstract" },
          { id: "grant", text: "Grant No.: 12345", section: "abstract" },
          { id: "body", text: "本研究以某大学课堂为样本。", section: null },
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund", "grant"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["body"]);
  });

  it("短标题中的大学二字不会被当作续行", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("fund", "基金项目：国家自然科学基金"),
          block("title", "大学课堂中的反馈"),
          block("body", "本研究以某大学课堂为样本。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["title", "body"]);
  });

  it("两句式 Funding 即使没有研究关键词也整块留正文", () => {
    const mixed = block("fund", "Funding: Supported by NSF (12345). The intervention improved learning outcomes.");
    const result = arrangeReadingPages([{ pageIndex: 0, blocks: [mixed] }]);
    expect(result.auxiliary).toHaveLength(0);
    expect(result.bodyPages[0].blocks[0]).toBe(mixed);
  });

  it("括号编号需同时具备资助上下文", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("fund", "基金项目：国家自然科学基金"),
          block("grant", "国家自然科学基金（2023J0001）"),
          block("design", "研究设计（Study 1）"),
          block("body", "本研究以某大学课堂为样本。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund", "grant"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["design", "body"]);
  });

  it("英文派生词 Fundamental/Granted/Award-winning 不作为资助上下文", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("fund", "基金项目：国家自然科学基金"),
          block("fundamental", "Fundamental research（STUDY1）"),
          block("award-winning", "Award-winning feedback（AWARD1）"),
          block("granted", "Granted autonomy（GRANT1）"),
          block("body", "本研究以某大学课堂为样本。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual([
      "fundamental",
      "award-winning",
      "granted",
      "body",
    ]);
  });

  it("合法独立 Grant/award/funds 与括号编号仍归末", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("fund", "基金项目：国家自然科学基金"),
          block("grant", "Independent Grant（NSF2023A01）"),
          block("award", "Research award（AWARD2024）"),
          block("funds", "Travel funds（FUND2023）"),
          block("body", "本研究以某大学课堂为样本。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund", "grant", "award", "funds"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["body"]);
  });

  it("项目式学习/课题研究/资助政策标题不因括号编号被移走", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("fund", "基金项目：国家自然科学基金"),
          block("grant", "国家自然科学基金（NSF2023A01）"),
          block("project", "项目式学习（Study 1）"),
          block("topic", "课题研究（Study 1）"),
          block("policy", "资助政策研究（Study 1）"),
          block("body", "本研究以某大学课堂为样本。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund", "grant"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["project", "topic", "policy", "body"]);
  });

  it("纯数字年份不是续行，带字母的基金编号仍归末", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("fund", "基金项目：国家自然科学基金"),
          block("grant", "国家自然科学基金（2023J0001）"),
          block("year", "研究设计（2023）"),
          block("body", "本研究以某大学课堂为样本。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund", "grant"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["year", "body"]);
  });

  it("Supported by evidence 标题不会被当作资助续行", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("fund", "基金项目：国家自然科学基金"),
          block("title", "Supported by evidence"),
          block("body", "本研究以某大学课堂为样本。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["title", "body"]);
  });

  it("短混合 Funding 含后续研究句时整块留正文", () => {
    const mixed = block("fund", "Funding: Supported by NSF (12345). This study examined feedback and learning.");
    const result = arrangeReadingPages([{ pageIndex: 0, blocks: [mixed] }]);
    expect(result.auxiliary).toHaveLength(0);
    expect(result.bodyPages[0].blocks[0]).toBe(mixed);
  });

  it("基金字段后的短标题不会被资助提示词误移", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("fund", "基金项目：国家自然科学基金"),
          block("title", "资助政策与学生反馈"),
          block("body", "本研究以某大学课堂为样本。"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["title", "body"]);
  });

  it("无日期的 Received 句子留正文，带日期字段仍归末", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [
          block("received-body", "Received feedback was analyzed in this study."),
          block("received-field", "Received October 28, 2013; Accepted January 14, 2014"),
        ],
      },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["received-field"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["received-body"]);
  });

  it("没有辅助块移动的页保留原 page 与 blocks 引用", () => {
    const page0 = { pageIndex: 0, blocks: [block("body", "正文")] };
    const page1 = { pageIndex: 1, blocks: [block("fund", "基金项目：国家自然科学基金")] };
    const result = arrangeReadingPages([page0, page1]);
    expect(result.bodyPages[0]).toBe(page0);
    expect(result.bodyPages[0].blocks).toBe(page0.blocks);
    expect(result.bodyPages[1]).not.toBe(page1);
    expect(result.bodyPages[1].blocks).not.toBe(page1.blocks);
    expect(result.bodyPages[1].blocks).toHaveLength(0);
  });

  it("不修改输入页面和块，输出保留原块引用", () => {
    const pages = [
      { pageIndex: 0, blocks: [block("fund", "基金项目：国家自然科学基金"), block("body", "正文段落")] },
      { pageIndex: 1, blocks: [block("more", "第二页正文")] },
    ];
    const snapshot = JSON.stringify(pages);
    const result = arrangeReadingPages(pages);
    expect(JSON.stringify(pages)).toBe(snapshot);
    expect(result.bodyPages[0]).not.toBe(pages[0]);
    expect(result.bodyPages[1]).toBe(pages[1]);
    expect(result.bodyPages[1].blocks).toBe(pages[1].blocks);
    expect(result.bodyPages[0].blocks[0]).toBe(pages[0].blocks[1]);
    expect(result.auxiliary[0].block).toBe(pages[0].blocks[0]);
  });
});
