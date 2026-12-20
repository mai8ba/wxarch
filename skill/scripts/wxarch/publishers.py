"""从已授权结果核对公众号及同一机构的公开候选。个人账号不扩展。"""
from __future__ import annotations

import csv
import json
import re
from decimal import Decimal
from pathlib import Path

from . import providers
from .library import MAX_TABLE, clean_text, safe_url
from .reports import cell, staged

ORG_TYPES = {"政府","企业","媒体","其他组织"}


def _read(path):
    if not path.is_file() or path.stat().st_size>MAX_TABLE:
        raise ValueError("请提供不超过 96 MiB 的本地资料。")
    data=json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(data,dict) and data.get("code",0) not in (0,"0"):
        raise ValueError("资料中的接口状态异常，请核对数据来源。")
    return data


def _id(rec):
    raw = rec.get("gh_id") or rec.get("ghid")
    return raw if isinstance(raw,str) and re.fullmatch(r"gh_[A-Za-z0-9_-]{3,96}",raw) else ""


def _charge(obj):
    value = str(obj.get("cost_money","")) if isinstance(obj,dict) else ""
    if re.fullmatch(r"\d{1,10}(?:\.\d{1,6})?",value):
        return str(Decimal(value))
    return None


def _name(value):
    return clean_text(value)[:256] if isinstance(value,str) else ""


def resolve(args, call=None):
    call=call or providers.request
    live=bool(args.from_article)
    if live and not safe_url(args.from_article):
        raise ValueError("请提供有效的微信文章链接。")
    if live and args.directory or not live and (args.confirm_paid or args.max_requests):
        raise ValueError("请在本地资料和第三方查询中选择一种方式。")
    if args.out and (args.out.suffix.lower()!=".csv" or args.out.exists() or args.out.is_symlink()):
        raise ValueError("请给出新的候选清单 CSV 文件名。")
    if args.plan:
        return dict(plan=True,source="dajiala" if live else "file",requests=0,
                    max_requests=(args.max_requests or 1) if live else 0)
    if live and (not args.confirm_paid or not args.max_requests):
        raise ValueError("查询会将文章链接发送至第三方，需同时设置 --confirm-paid 和 --max-requests 1 或 2。")
    queries=0
    costs=[]
    if live:
        queries+=1
        payload=call("dajiala","principal_info",{"url":safe_url(args.from_article)})
        costs.append(_charge(payload))
    else:
        payload=_read(args.profile)
    profile=providers._dict(providers._dict(payload).get("data",payload))
    kind=_name(profile.get("customer_type"))
    owner=_name(profile.get("owner_name"))
    verified=profile.get("verify_status")=="已认证" and kind in ORG_TYPES and bool(owner)
    seed=_id(profile)
    if not seed:
        raise ValueError("资料缺少有效的发布账号原始 ID。")
    rows=[dict(ghid=seed,account=_name(profile.get("nick_name")),match="发布账号")]
    result=dict(organization=owner if verified else "",requests=queries,reported_costs=costs,
                candidates=rows,skipped=0,duplicates=0,reason="single")
    if not verified:
        result["reason"]="unverified_or_personal"
        return result
    if live and args.max_requests==2:
        try:
            response=call("dajiala","owner_search_mp",{"name":owner})
        except RuntimeError:
            raise RuntimeError("主体查询已执行，关联账号查询未确认成功，请先核对第三方账单，不会自动重试。") from None
        result["requests"]+=1
        costs.append(_charge(response))
    elif not live and args.directory:
        response=_read(args.directory)
    else:
        return result
    source=providers._array(response if isinstance(response,list) else providers._dict(response).get("data"))
    seen={seed}
    result["reason"]="directory"
    for record in source:
        if not isinstance(record,dict):
            result["skipped"]+=1
            continue
        key,name=_id(record),_name(record.get("wxname"))
        if not key or not name or "已注销" in name or record.get("owner")!=owner:
            result["skipped"]+=1
            continue
        if key in seen:
            result["duplicates"]+=1
            continue
        rows.append(dict(ghid=key,account=name,match="同名机构候选"))
        seen.add(key)
    return result


def run(args):
    result=resolve(args)
    if args.out and not args.plan:
        def write(path):
            with path.open("w",encoding="utf-8-sig",newline="") as f:
                writer=csv.writer(f)
                writer.writerow(["公众号","公众号原始 ID","关系","机构名称"])
                for row in result["candidates"]:
                    writer.writerow([cell(row["account"]),row["ghid"],row["match"],cell(result["organization"])])
        staged(args.out,write)
    if args.json:
        print(json.dumps(result,ensure_ascii=False))
    elif args.plan:
        print(f"预览，尚未查询。本次最多 {result['max_requests']} 次第三方请求，不会自动下载历史。")
    else:
        print("已确认发布账号。其他账号仅供人工核对，机构同名不能证明运营人或历史覆盖范围。")
        if result["reason"]=="unverified_or_personal":
            print("没有可核对的已认证机构名称，仅列出发布账号。")
        for row in result["candidates"]:
            print(row["match"],row["account"],row["ghid"])
        if result["requests"]:
            print("第三方请求次数",result["requests"],"来源报告金额",result["reported_costs"])
        if args.out:
            print("已保存",args.out)
    return 0


def register(sub):
    p=sub.add_parser("publishers",help="核对文章发布账号和已认证机构的同名候选，个人号不扩展",allow_abbrev=False)
    src=p.add_mutually_exclusive_group(required=True)
    src.add_argument("--profile",type=Path,help="保存的主体信息 JSON")
    src.add_argument("--from-article",help="使用第三方按次查询，需要明确付费确认")
    p.add_argument("--directory",type=Path,help="可选的本地机构账号清单 JSON")
    p.add_argument("--plan",action="store_true")
    p.add_argument("--confirm-paid",action="store_true",help="允许发送文章链接，按次付费查询")
    p.add_argument("--max-requests",type=int,choices=(1,2),help="1 只查发布主体，2 允许再按机构名称读取候选")
    p.add_argument("-o","--out",type=Path,help="仅导出候选账号和匹配依据 CSV")
    p.add_argument("--json",action="store_true")
    p.set_defaults(func=run)
