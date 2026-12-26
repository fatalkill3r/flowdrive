import tempfile,zipfile
from django.contrib.auth.hashers import check_password
from django.db.models import F
from django.http import FileResponse,Http404,HttpResponseBadRequest
from django.views.decorators.http import require_POST
from django.shortcuts import get_object_or_404,render,redirect
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from apps.files.models import File,Folder
from apps.files.services.preview import preview_kind
from apps.files.services.storage import open_file
from apps.files.services.thumbnails import open_thumbnail,open_image_preview
from .models import ShareLink
from apps.activity.models import Activity
from apps.analytics.tracking import downloaded, preview_page
def _public_event(link,action,item): Activity.objects.create(user=link.created_by,action=action,object_type="folder" if isinstance(item,Folder) else "file",object_uuid=item.uuid,object_name=getattr(item,"name",getattr(item,"display_name","")),metadata={"public":True})

def _link(token):
    link=get_object_or_404(ShareLink.objects.select_related("file","folder","created_by"),token=token)
    if not link.available:return None
    return link
def _unlocked(request,link): return not link.password_hash or request.session.get(f"share_link_{link.uuid}") is True
def _file_for_link(link,file_uuid):
    item=get_object_or_404(File.objects.active(),uuid=file_uuid);allowed=item.pk==link.file_id if link.file_id else False
    if link.folder_id:
        node=item.folder
        while node:
            if node.pk==link.folder_id:allowed=True;break
            node=node.parent
    if not allowed:raise Http404
    return item
def public_item(request,token,folder_uuid=None):
    link=_link(token)
    if not link:return render(request,"sharing/link_unavailable.html",status=410)
    if not _unlocked(request,link):
        if request.method=="POST" and check_password(request.POST.get("password",""),link.password_hash): request.session[f"share_link_{link.uuid}"]=True; return redirect(request.path)
        if request.method=="POST":
            from apps.audit.services.audit import record
            record("PUBLIC_LINK_PASSWORD_FAILED",obj=link.item,result="denied")
        return render(request,"sharing/password.html",{"invalid":request.method=="POST"})
    ShareLink.objects.filter(pk=link.pk).update(access_count=F("access_count")+1,last_accessed_at=timezone.now())
    _public_event(link,"public_access",link.item)
    if link.file:return preview_page(request,"sharing/public_file.html",{"link":link,"item":link.file,"kind":preview_kind(link.file)})
    root=link.folder; folder=root
    if folder_uuid:
        folder=get_object_or_404(Folder.objects.active(),uuid=folder_uuid)
        node=folder; contained=False
        while node:
            if node.pk==root.pk:contained=True;break
            node=node.parent
        if not contained:raise Http404
    return render(request,"sharing/public_folder.html",{"link":link,"root":root,"folder":folder,"folders":folder.children.active(),"files":folder.files.active()})
@xframe_options_sameorigin
def public_file(request,token,file_uuid,download=False):
    link=_link(token)
    if not link or not _unlocked(request,link):raise Http404
    item=_file_for_link(link,file_uuid)
    if download and not link.allow_download:raise Http404
    safe_preview=preview_kind(item) in ("image","pdf","audio","video")
    if not download and not safe_preview:raise Http404
    if not download and item.mime_type == "video/mp4" and getattr(item, "reel_clip", None):
        from apps.reels.media import stream_video
        return stream_video(request, open_file(item))
    response = FileResponse(open_file(item),as_attachment=download,filename=item.display_name if download else None,content_type=item.mime_type)
    if download and request.method == "GET":
        _public_event(link,"public_download",item)
        return downloaded(request, response, [item], link)
    return response
def public_preview_page(request,token,file_uuid):
    link=_link(token)
    if not link or not _unlocked(request,link):raise Http404
    item=_file_for_link(link,file_uuid)
    kind=preview_kind(item);previous_item=next_item=None;gallery_index=gallery_count=None
    if link.folder_id and kind=="image" and item.folder_id:
        gallery=list(item.folder.files.active().filter(extension__in=("png","jpg","jpeg","gif","webp")).order_by("display_name"))
        for index,candidate in enumerate(gallery):
            if candidate.pk==item.pk:
                gallery_index=index+1;gallery_count=len(gallery)
                if index:previous_item=gallery[index-1]
                if index+1<len(gallery):next_item=gallery[index+1]
                break
    return preview_page(request,"sharing/public_file.html",{"link":link,"item":item,"kind":kind,"previous_item":previous_item,"next_item":next_item,"gallery_index":gallery_index,"gallery_count":gallery_count})
def public_reel_poster(request, token, file_uuid):
    from apps.reels.media import reel_poster

    link = _link(token)
    if not link or not _unlocked(request, link):
        raise Http404
    item = _file_for_link(link, file_uuid)
    if not item.has_reel_cover:
        raise Http404
    return reel_poster(item)


def public_thumbnail(request,token,file_uuid):
    link=_link(token)
    if not link or not _unlocked(request,link):raise Http404
    item=_file_for_link(link,file_uuid)
    if not item.has_thumbnail:raise Http404
    try:stream,content_type=open_thumbnail(item)
    except OSError:raise Http404
    response=FileResponse(stream,content_type=content_type);response["Cache-Control"]="private, max-age=86400";return response
def public_image_preview(request,token,file_uuid):
    link=_link(token)
    if not link or not _unlocked(request,link):raise Http404
    item=_file_for_link(link,file_uuid)
    if preview_kind(item)!="image":raise Http404
    try:stream,content_type=open_image_preview(item)
    except OSError:raise Http404
    response=FileResponse(stream,content_type=content_type);response["Cache-Control"]="private, max-age=604800, immutable";response["ETag"]=f'"{item.checksum}-preview-1920"';return response
def public_folder_zip(request,token):
    link=_link(token)
    if not link or not link.folder_id or not link.allow_download or not _unlocked(request,link):raise Http404
    temp=tempfile.TemporaryFile()
    members = []
    with zipfile.ZipFile(temp,"w",zipfile.ZIP_DEFLATED) as archive:
        def add(folder,prefix=""):
            for item in folder.files.active().select_related("reel_clip"):
                with open_file(item) as stream:archive.write(stream.name,prefix+item.display_name)
                if item.has_reel_cover: members.append(item)
            for child in folder.children.active():add(child,prefix+child.name+"/")
        add(link.folder,link.folder.name+"/")
    temp.seek(0);return downloaded(request, FileResponse(temp,as_attachment=True,filename=f"{link.folder.name}.zip"), members, link, archive=True)
@require_POST
def public_selected_zip(request,token):
    link=_link(token)
    if not link or not link.folder_id or not link.allow_download or not _unlocked(request,link):raise Http404
    values=request.POST.getlist("files")
    if not values or len(values)>1000:return HttpResponseBadRequest("Select between 1 and 1,000 files.")
    selected=[];seen=set()
    for value in values:
        if value in seen:continue
        seen.add(value);selected.append(_file_for_link(link,value))
    temp=tempfile.TemporaryFile()
    with zipfile.ZipFile(temp,"w",zipfile.ZIP_DEFLATED) as archive:
        for item in selected:
            with open_file(item) as stream:archive.write(stream.name,item.display_name)
            _public_event(link,"public_download",item)
    temp.seek(0);return downloaded(request, FileResponse(temp,as_attachment=True,filename=f"{link.folder.name}-selected.zip"), selected, link, archive=True)
