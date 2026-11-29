import React,{useEffect,useRef,useState} from 'react';
import {Camera} from 'lucide-react';

export default function MobileCapture({onFiles,disabled=false}){
  const input=useRef(null);
  return <><input ref={input} type="file" accept="image/jpeg,image/png" capture="environment" hidden aria-label="Chụp ảnh hóa đơn" onChange={event=>{const files=Array.from(event.target.files||[]);if(files.length)onFiles(files);event.target.value=''}}/>
    <button type="button" className="btn btn-muted mobile-capture-action" disabled={disabled} onClick={()=>input.current?.click()} aria-label="Chụp ảnh hóa đơn bằng camera"><Camera size={19}/><span>Chụp hóa đơn</span></button></>;
}

export function LocalImagePreview({file}){
  const [url,setUrl]=useState('');
  useEffect(()=>{
    setUrl('');
    if(!file||!file.size||file.size>20*1024*1024||!/^image\/(jpeg|png)$/.test(file.type))return;
    const next=URL.createObjectURL(file);setUrl(next);
    return()=>URL.revokeObjectURL(next);
  },[file]);
  return url?<img className="mobile-file-preview" src={url} alt={`Xem trước ${file.name}`} loading="lazy"/>:null;
}
